import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.db.session import Base
from app.models.competency import Competency, CompetencyDimension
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
from app.models.skill import Skill
from app.models.taxonomy import (
    DisciplineSubject,
    EngineeringDiscipline,
    LearningObjective,
    Subject,
    Topic,
    TopicSkill,
)
from app.models.user import User
from app.repositories.preparation_catalog import (
    PreparationCatalogRepository,
)
from tests.postgres_harness import PostgresSchemaHarness


def _sha256(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _sqlite_session(tmp_path: Path) -> tuple[Session, Engine]:
    db_file = tmp_path / "prep_catalog_repo_test.db"
    engine = create_engine(f"sqlite:///{db_file.as_posix()}")

    @event.listens_for(engine, "connect")
    def _set_fk_pragma(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return session_local(), engine


def _seed_preparation_dataset(db: Session) -> dict[str, object]:
    uid = uuid.uuid4().hex[:8]
    now = datetime.now(UTC)
    t_old = now - timedelta(days=5)
    t_mid = now - timedelta(days=2)
    t_new = now - timedelta(hours=3)

    u1 = User(
        email=f"prep_u1_{uid}@nextround.in",
        name="Prep U1",
        hashed_password="pwd",
        username=f"prep_u1_{uid}",
    )
    u2 = User(
        email=f"prep_u2_{uid}@nextround.in",
        name="Prep U2",
        hashed_password="pwd",
        username=f"prep_u2_{uid}",
    )
    db.add_all([u1, u2])
    db.flush()

    # Skills
    skill_py = Skill(
        canonical_name=f"Python-{uid}",
        category="Programming Language",
        aliases=[f"py-{uid}"],
    )
    skill_sql = Skill(
        canonical_name=f"SQL-{uid}",
        category="Database",
        aliases=[],
    )
    skill_unmapped = Skill(
        canonical_name=f"UnmappedSkill-{uid}",
        category="Other",
        aliases=[],
    )
    db.add_all([skill_py, skill_sql, skill_unmapped])
    db.flush()

    # Taxonomy: Disciplines, Subjects, Topics
    disc_cs = EngineeringDiscipline(
        identifier=f"cs-{uid}",
        name="Computer Science",
        description="CS",
        is_active=True,
    )
    disc_inactive = EngineeringDiscipline(
        identifier=f"old-disc-{uid}",
        name="Inactive Discipline",
        description="Inactive",
        is_active=False,
    )
    subj_core = Subject(
        identifier=f"backend-{uid}",
        name="Backend Systems",
        description="Backend",
        is_active=True,
    )
    subj_inactive = Subject(
        identifier=f"old-subj-{uid}",
        name="Old Subject",
        description="Old",
        is_active=False,
    )
    db.add_all([disc_cs, disc_inactive, subj_core, subj_inactive])
    db.flush()

    db.add_all(
        [
            DisciplineSubject(
                discipline_id=disc_cs.id,
                subject_id=subj_core.id,
                order_index=0,
                is_core=True,
            ),
            DisciplineSubject(
                discipline_id=disc_inactive.id,
                subject_id=subj_core.id,
                order_index=1,
                is_core=False,
            ),
        ]
    )

    topic_shared = Topic(
        subject_id=subj_core.id,
        identifier=f"data-access-{uid}",
        name="Data Access",
        description="Python + SQL",
        order_index=0,
        is_active=True,
    )
    topic_py_only = Topic(
        subject_id=subj_core.id,
        identifier=f"async-io-{uid}",
        name="Async IO",
        description="Python async",
        order_index=1,
        is_active=True,
    )
    topic_inactive = Topic(
        subject_id=subj_core.id,
        identifier=f"legacy-topic-{uid}",
        name="Legacy Topic",
        description="Inactive",
        order_index=2,
        is_active=False,
    )
    topic_in_inactive_subj = Topic(
        subject_id=subj_inactive.id,
        identifier=f"hidden-topic-{uid}",
        name="Hidden Topic",
        description="Inactive subj",
        order_index=0,
        is_active=True,
    )
    db.add_all([topic_shared, topic_py_only, topic_inactive, topic_in_inactive_subj])
    db.flush()

    # TopicSkill: both Python and SQL map to topic_shared; Python also maps to topic_py_only & inactive
    db.add_all(
        [
            TopicSkill(topic_id=topic_shared.id, skill_id=skill_py.id),
            TopicSkill(topic_id=topic_shared.id, skill_id=skill_sql.id),
            TopicSkill(topic_id=topic_py_only.id, skill_id=skill_py.id),
            TopicSkill(topic_id=topic_inactive.id, skill_id=skill_py.id),
            TopicSkill(topic_id=topic_in_inactive_subj.id, skill_id=skill_py.id),
        ]
    )

    # Competencies & LearningObjectives
    comp_py_know = Competency(
        skill_id=skill_py.id,
        identifier=f"py-async-know-{uid}",
        name="Async Knowledge",
        description="Asyncio fundamentals",
        dimension=CompetencyDimension.KNOWLEDGE,
        is_active=True,
    )
    comp_py_no_lo = Competency(
        skill_id=skill_py.id,
        identifier=f"py-debug-no-lo-{uid}",
        name="Debug Without LO",
        description="No active LO",
        dimension=CompetencyDimension.DEBUGGING_CODE_COMPREHENSION,
        is_active=True,
    )
    comp_py_inactive = Competency(
        skill_id=skill_py.id,
        identifier=f"py-inactive-{uid}",
        name="Inactive Comp",
        description="Inactive",
        dimension=CompetencyDimension.KNOWLEDGE,
        is_active=False,
    )
    db.add_all([comp_py_know, comp_py_no_lo, comp_py_inactive])
    db.flush()

    lo_async = LearningObjective(
        topic_id=topic_py_only.id,
        competency_id=comp_py_know.id,
        identifier=f"lo-async-loop-{uid}",
        title="Event Loop Mechanics",
        description="Understand event loop",
        is_active=True,
    )
    lo_inactive = LearningObjective(
        topic_id=topic_py_only.id,
        competency_id=comp_py_know.id,
        identifier=f"lo-async-old-{uid}",
        title="Old Async LO",
        description="Inactive LO",
        is_active=False,
    )
    lo_no_lo_comp_inactive = LearningObjective(
        topic_id=topic_inactive.id,
        competency_id=comp_py_no_lo.id,
        identifier=f"lo-on-inactive-topic-{uid}",
        title="LO on Inactive Topic",
        description="Should be excluded",
        is_active=True,
    )
    db.add_all([lo_async, lo_inactive, lo_no_lo_comp_inactive])
    db.flush()

    # StudyMaterials: v1 superseded by v2 PUBLISHED, plus v3 DRAFT, archived, topic-level fallback
    sm_v1 = StudyMaterial(
        topic_id=topic_py_only.id,
        learning_objective_id=lo_async.id,
        identifier=f"sm-async-guide-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        material_type=StudyMaterialType.EXPLANATION,
        title="Async Guide v1",
        summary="v1 summary",
        body_markdown="# v1",
        difficulty=LearningDifficulty.BEGINNER,
        estimated_minutes=10,
        order_index=0,
        content_hash=_sha256(f"sm1-{uid}"),
    )
    sm_v2 = StudyMaterial(
        topic_id=topic_py_only.id,
        learning_objective_id=lo_async.id,
        identifier=f"sm-async-guide-{uid}",
        version=2,
        status=ContentStatus.PUBLISHED,
        material_type=StudyMaterialType.EXPLANATION,
        title="Async Guide v2",
        summary="v2 summary",
        body_markdown="# v2",
        difficulty=LearningDifficulty.BEGINNER,
        estimated_minutes=12,
        order_index=0,
        content_hash=_sha256(f"sm2-{uid}"),
    )
    sm_v3_draft = StudyMaterial(
        topic_id=topic_py_only.id,
        learning_objective_id=lo_async.id,
        identifier=f"sm-async-guide-{uid}",
        version=3,
        status=ContentStatus.DRAFT,
        material_type=StudyMaterialType.EXPLANATION,
        title="Async Guide v3 Draft",
        summary="draft",
        body_markdown="# v3",
        difficulty=LearningDifficulty.BEGINNER,
        estimated_minutes=15,
        order_index=0,
        content_hash=_sha256(f"sm3-{uid}"),
    )
    sm_topic_fallback = StudyMaterial(
        topic_id=topic_shared.id,
        learning_objective_id=None,
        identifier=f"sm-sql-notes-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        material_type=StudyMaterialType.REVISION_NOTE,
        title="Data Access Notes",
        summary="Topic-level fallback",
        body_markdown="# Notes",
        difficulty=LearningDifficulty.INTERMEDIATE,
        estimated_minutes=8,
        order_index=1,
        content_hash=_sha256(f"sm-fb-{uid}"),
    )
    sm_archived = StudyMaterial(
        topic_id=topic_shared.id,
        learning_objective_id=None,
        identifier=f"sm-archived-{uid}",
        version=1,
        status=ContentStatus.ARCHIVED,
        material_type=StudyMaterialType.FORMULA_SHEET,
        title="Archived Sheet",
        summary="Archived",
        body_markdown="# Archived",
        difficulty=LearningDifficulty.BEGINNER,
        estimated_minutes=5,
        order_index=2,
        content_hash=_sha256(f"sm-arch-{uid}"),
    )
    sm_inactive_lo = StudyMaterial(
        topic_id=topic_py_only.id,
        learning_objective_id=lo_inactive.id,
        identifier=f"sm-inactive-lo-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        material_type=StudyMaterialType.EXPLANATION,
        title="Hidden LO Material",
        summary="Inactive LO",
        body_markdown="# Hidden",
        difficulty=LearningDifficulty.BEGINNER,
        estimated_minutes=5,
        order_index=3,
        content_hash=_sha256(f"sm-inact-lo-{uid}"),
    )
    db.add_all(
        [sm_v1, sm_v2, sm_v3_draft, sm_topic_fallback, sm_archived, sm_inactive_lo]
    )
    db.flush()

    # ExternalResources: AVAILABLE, UNVERIFIED, UNAVAILABLE, DRAFT
    er_avail = ExternalResource(
        url=f"https://docs.python.org/3/library/asyncio.html?u={uid}",
        normalized_url=f"https://docs.python.org/3/library/asyncio.html?u={uid}",
        title="Python Asyncio Docs",
        description="Official docs",
        provider="Python.org",
        resource_type=ExternalResourceType.DOCUMENTATION,
        difficulty=LearningDifficulty.INTERMEDIATE,
        access_type=ExternalAccessType.FREE,
        status=ContentStatus.PUBLISHED,
        availability_status=ResourceAvailabilityStatus.AVAILABLE,
    )
    er_unverified = ExternalResource(
        url=f"https://example.com/sql-guide-{uid}",
        normalized_url=f"https://example.com/sql-guide-{uid}",
        title="SQL Guide",
        description="Unverified but published",
        provider="Example",
        resource_type=ExternalResourceType.TUTORIAL,
        difficulty=LearningDifficulty.BEGINNER,
        access_type=ExternalAccessType.FREE,
        status=ContentStatus.PUBLISHED,
        availability_status=ResourceAvailabilityStatus.UNVERIFIED,
    )
    er_unavailable = ExternalResource(
        url=f"https://example.com/dead-link-{uid}",
        normalized_url=f"https://example.com/dead-link-{uid}",
        title="Dead Link",
        description="Unavailable resource",
        provider="Example",
        resource_type=ExternalResourceType.TUTORIAL,
        difficulty=LearningDifficulty.BEGINNER,
        access_type=ExternalAccessType.FREE,
        status=ContentStatus.PUBLISHED,
        availability_status=ResourceAvailabilityStatus.UNAVAILABLE,
    )
    er_draft = ExternalResource(
        url=f"https://example.com/draft-link-{uid}",
        normalized_url=f"https://example.com/draft-link-{uid}",
        title="Draft Link",
        description="Draft resource",
        provider="Example",
        resource_type=ExternalResourceType.COURSE,
        difficulty=LearningDifficulty.BEGINNER,
        access_type=ExternalAccessType.FREE,
        status=ContentStatus.DRAFT,
        availability_status=ResourceAvailabilityStatus.AVAILABLE,
    )
    db.add_all([er_avail, er_unverified, er_unavailable, er_draft])
    db.flush()

    db.add_all(
        [
            ExternalResourceTopic(
                external_resource_id=er_avail.id,
                topic_id=topic_py_only.id,
                learning_objective_id=lo_async.id,
                order_index=0,
            ),
            ExternalResourceTopic(
                external_resource_id=er_unverified.id,
                topic_id=topic_shared.id,
                learning_objective_id=None,
                order_index=1,
            ),
            ExternalResourceTopic(
                external_resource_id=er_unavailable.id,
                topic_id=topic_shared.id,
                learning_objective_id=None,
                order_index=0,
            ),
            ExternalResourceTopic(
                external_resource_id=er_draft.id,
                topic_id=topic_shared.id,
                learning_objective_id=None,
                order_index=2,
            ),
        ]
    )

    # PracticeItems: versioned objective MCQ (v1 ARCHIVED, v2 PUBLISHED), self-assessed, unattempted
    pi_mcq_v1 = PracticeItem(
        identifier=f"pi-async-mcq-{uid}",
        version=1,
        status=ContentStatus.ARCHIVED,
        topic_id=topic_py_only.id,
        learning_objective_id=lo_async.id,
        question_type=PracticeQuestionType.MCQ,
        title="Async MCQ v1",
        prompt_markdown="Question v1?",
        difficulty=LearningDifficulty.BEGINNER,
        estimated_minutes=3,
        candidate_payload={"options": ["A", "B"]},
        evaluator_config={"correct_option": "A"},
        explanation_markdown="Secret v1 explanation",
        content_hash=_sha256(f"pi1-{uid}"),
    )
    pi_mcq_v2 = PracticeItem(
        identifier=f"pi-async-mcq-{uid}",
        version=2,
        status=ContentStatus.PUBLISHED,
        topic_id=topic_py_only.id,
        learning_objective_id=lo_async.id,
        question_type=PracticeQuestionType.MCQ,
        title="Async MCQ v2",
        prompt_markdown="Question v2?",
        difficulty=LearningDifficulty.BEGINNER,
        estimated_minutes=4,
        candidate_payload={"options": ["A", "B"]},
        evaluator_config={"correct_option": "B"},
        explanation_markdown="Secret v2 explanation",
        content_hash=_sha256(f"pi2-{uid}"),
    )
    pi_self = PracticeItem(
        identifier=f"pi-sql-self-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=topic_shared.id,
        learning_objective_id=None,
        question_type=PracticeQuestionType.SELF_ASSESSED,
        title="SQL Self Check",
        prompt_markdown="Explain indexes",
        difficulty=LearningDifficulty.INTERMEDIATE,
        estimated_minutes=5,
        candidate_payload={},
        evaluator_config={"rubric": "check"},
        explanation_markdown="Self explanation",
        content_hash=_sha256(f"piself-{uid}"),
    )
    pi_unattempted = PracticeItem(
        identifier=f"pi-sql-num-{uid}",
        version=1,
        status=ContentStatus.PUBLISHED,
        topic_id=topic_shared.id,
        learning_objective_id=None,
        question_type=PracticeQuestionType.NUMERICAL,
        title="SQL Numerical",
        prompt_markdown="Count rows",
        difficulty=LearningDifficulty.INTERMEDIATE,
        estimated_minutes=5,
        candidate_payload={},
        evaluator_config={"expected": 42},
        explanation_markdown="42",
        content_hash=_sha256(f"pinum-{uid}"),
    )
    db.add_all([pi_mcq_v1, pi_mcq_v2, pi_self, pi_unattempted])
    db.flush()

    # Practice Sessions & Attempts for u1 (and u2 isolation)
    sess_u1_v1 = PracticeSession(
        user_id=u1.id,
        topic_id=topic_py_only.id,
        status=PracticeSessionStatus.COMPLETED,
        started_at=t_old,
        completed_at=t_old + timedelta(minutes=5),
    )
    sess_u1_v2 = PracticeSession(
        user_id=u1.id,
        topic_id=topic_py_only.id,
        status=PracticeSessionStatus.ACTIVE,
        started_at=t_mid,
    )
    sess_u2 = PracticeSession(
        user_id=u2.id,
        topic_id=topic_shared.id,
        status=PracticeSessionStatus.COMPLETED,
        started_at=t_new,
        completed_at=t_new + timedelta(minutes=2),
    )
    db.add_all([sess_u1_v1, sess_u1_v2, sess_u2])
    db.flush()

    db.add_all(
        [
            PracticeSessionItem(
                session_id=sess_u1_v1.id, practice_item_id=pi_mcq_v1.id, order_index=0
            ),
            PracticeSessionItem(
                session_id=sess_u1_v2.id, practice_item_id=pi_mcq_v2.id, order_index=0
            ),
            PracticeSessionItem(
                session_id=sess_u1_v2.id, practice_item_id=pi_self.id, order_index=1
            ),
            PracticeSessionItem(
                session_id=sess_u2.id, practice_item_id=pi_unattempted.id, order_index=0
            ),
        ]
    )
    db.flush()

    # u1: v1 INCORRECT (t_old), v2 PARTIALLY_CORRECT (t_mid) -> latest is PARTIALLY_CORRECT across versions
    att_v1 = PracticeAttempt(
        session_id=sess_u1_v1.id,
        user_id=u1.id,
        practice_item_id=pi_mcq_v1.id,
        attempt_number=1,
        status=PracticeAttemptStatus.EVALUATED,
        response_payload={"selected": "B"},
        submitted_at=t_old,
    )
    att_v2 = PracticeAttempt(
        session_id=sess_u1_v2.id,
        user_id=u1.id,
        practice_item_id=pi_mcq_v2.id,
        attempt_number=1,
        status=PracticeAttemptStatus.EVALUATED,
        response_payload={"selected": "A"},
        submitted_at=t_mid,
    )
    att_self = PracticeAttempt(
        session_id=sess_u1_v2.id,
        user_id=u1.id,
        practice_item_id=pi_self.id,
        attempt_number=1,
        status=PracticeAttemptStatus.EVALUATED,
        response_payload={"notes": "done"},
        submitted_at=t_new,
    )
    att_u2 = PracticeAttempt(
        session_id=sess_u2.id,
        user_id=u2.id,
        practice_item_id=pi_unattempted.id,
        attempt_number=1,
        status=PracticeAttemptStatus.EVALUATED,
        response_payload={"value": 42},
        submitted_at=t_new,
    )
    db.add_all([att_v1, att_v2, att_self, att_u2])
    db.flush()

    db.add_all(
        [
            PracticeEvaluation(
                attempt_id=att_v1.id,
                outcome=PracticeOutcome.INCORRECT,
                is_objectively_evaluable=True,
                counts_toward_practice_accuracy=True,
                evaluator_version="mcq-v1",
                feedback_summary="Incorrect",
            ),
            PracticeEvaluation(
                attempt_id=att_v2.id,
                outcome=PracticeOutcome.PARTIALLY_CORRECT,
                is_objectively_evaluable=True,
                counts_toward_practice_accuracy=True,
                evaluator_version="mcq-v1",
                feedback_summary="Partial",
            ),
            PracticeEvaluation(
                attempt_id=att_self.id,
                outcome=PracticeOutcome.SELF_COMPLETED,
                is_objectively_evaluable=False,
                counts_toward_practice_accuracy=False,
                evaluator_version="self-v1",
                feedback_summary="Self completed",
            ),
            PracticeEvaluation(
                attempt_id=att_u2.id,
                outcome=PracticeOutcome.CORRECT,
                is_objectively_evaluable=True,
                counts_toward_practice_accuracy=True,
                evaluator_version="num-v1",
                feedback_summary="Correct",
            ),
        ]
    )
    db.commit()

    return {
        "u1": u1,
        "u2": u2,
        "skill_py": skill_py,
        "skill_sql": skill_sql,
        "skill_unmapped": skill_unmapped,
        "disc_cs": disc_cs,
        "disc_inactive": disc_inactive,
        "subj_core": subj_core,
        "topic_shared": topic_shared,
        "topic_py_only": topic_py_only,
        "topic_inactive": topic_inactive,
        "comp_py_know": comp_py_know,
        "comp_py_no_lo": comp_py_no_lo,
        "comp_py_inactive": comp_py_inactive,
        "lo_async": lo_async,
        "sm_v2": sm_v2,
        "sm_topic_fallback": sm_topic_fallback,
        "er_avail": er_avail,
        "er_unverified": er_unverified,
        "pi_mcq_v2": pi_mcq_v2,
        "pi_self": pi_self,
        "pi_unattempted": pi_unattempted,
    }


def _assert_preparation_catalog_behavior(db: Session, ctx: dict[str, object]) -> None:
    u1: User = ctx["u1"]  # type: ignore[assignment]
    u2: User = ctx["u2"]  # type: ignore[assignment]
    skill_py: Skill = ctx["skill_py"]  # type: ignore[assignment]
    skill_sql: Skill = ctx["skill_sql"]  # type: ignore[assignment]
    skill_unmapped: Skill = ctx["skill_unmapped"]  # type: ignore[assignment]
    disc_cs: EngineeringDiscipline = ctx["disc_cs"]  # type: ignore[assignment]
    topic_shared: Topic = ctx["topic_shared"]  # type: ignore[assignment]
    topic_py_only: Topic = ctx["topic_py_only"]  # type: ignore[assignment]
    comp_py_know: Competency = ctx["comp_py_know"]  # type: ignore[assignment]
    comp_py_no_lo: Competency = ctx["comp_py_no_lo"]  # type: ignore[assignment]
    lo_async: LearningObjective = ctx["lo_async"]  # type: ignore[assignment]
    sm_v2: StudyMaterial = ctx["sm_v2"]  # type: ignore[assignment]
    sm_topic_fallback: StudyMaterial = ctx["sm_topic_fallback"]  # type: ignore[assignment]
    er_avail: ExternalResource = ctx["er_avail"]  # type: ignore[assignment]
    er_unverified: ExternalResource = ctx["er_unverified"]  # type: ignore[assignment]
    pi_mcq_v2: PracticeItem = ctx["pi_mcq_v2"]  # type: ignore[assignment]
    pi_self: PracticeItem = ctx["pi_self"]  # type: ignore[assignment]
    pi_unattempted: PracticeItem = ctx["pi_unattempted"]  # type: ignore[assignment]

    repo = PreparationCatalogRepository(db)

    # Empty inputs short-circuit cleanly
    empty_map = repo.resolve_skill_mappings([])
    assert empty_map.competency_objectives == []
    assert empty_map.topic_mappings == []
    assert empty_map.topics_by_id == {}
    empty_res = repo.fetch_preparation_resources([])
    assert empty_res.study_materials == []
    assert empty_res.external_resources == []
    assert empty_res.practice_items == []
    assert repo.fetch_candidate_practice_telemetry(u1.id, []) == {}

    # 1. Resolve skill mappings (shared topic, competency+LO, unmapped skill, inactive exclusions)
    mappings = repo.resolve_skill_mappings(
        [skill_py.id, skill_sql.id, skill_unmapped.id]
    )

    # Competency paths: comp_py_know -> lo_async, comp_py_no_lo -> None (inactive topic LO excluded),
    # comp_py_inactive excluded
    comp_pairs = {
        (c.competency_id, c.learning_objective_id)
        for c in mappings.competency_objectives
    }
    assert comp_pairs == {(comp_py_know.id, lo_async.id), (comp_py_no_lo.id, None)}

    # TopicSkill paths: only active topics on active subjects
    ts_pairs = {(m.skill_id, m.topic_id) for m in mappings.topic_mappings}
    assert ts_pairs == {
        (skill_py.id, topic_shared.id),
        (skill_py.id, topic_py_only.id),
        (skill_sql.id, topic_shared.id),
    }
    assert set(mappings.topics_by_id.keys()) == {topic_shared.id, topic_py_only.id}
    # Only active discipline context attached
    assert [
        d.discipline_id for d in mappings.topics_by_id[topic_shared.id].disciplines
    ] == [disc_cs.id]

    # 2. Batch-fetch preparation resources
    resources = repo.fetch_preparation_resources(
        topic_ids=[topic_shared.id, topic_py_only.id],
        learning_objective_ids=[lo_async.id],
    )
    assert [m.id for m in resources.study_materials] == [sm_v2.id, sm_topic_fallback.id]
    assert [e.resource_id for e in resources.external_resources] == [
        er_avail.id,
        er_unverified.id,
    ]
    assert {p.id for p in resources.practice_items} == {
        pi_mcq_v2.id,
        pi_self.id,
        pi_unattempted.id,
    }
    for p in resources.practice_items:
        assert not hasattr(p, "evaluator_config")
        assert not hasattr(p, "explanation_markdown")

    # 3. Candidate practice telemetry across versions & isolation
    telemetry_u1 = repo.fetch_candidate_practice_telemetry(
        u1.id, [pi_mcq_v2.identifier, pi_self.identifier, pi_unattempted.identifier]
    )
    assert set(telemetry_u1.keys()) == {pi_mcq_v2.identifier, pi_self.identifier}

    mcq_tel = telemetry_u1[pi_mcq_v2.identifier]
    assert mcq_tel.total_attempts == 2  # v1 + v2 grouped by identifier
    assert mcq_tel.objective_attempts_count == 2
    assert mcq_tel.correct_attempts == 0
    assert mcq_tel.partially_correct_attempts == 1
    assert mcq_tel.incorrect_attempts == 1
    assert mcq_tel.latest_attempt_outcome == PracticeOutcome.PARTIALLY_CORRECT
    assert mcq_tel.latest_attempt_is_objectively_evaluable is True
    assert mcq_tel.latest_objective_outcome == PracticeOutcome.PARTIALLY_CORRECT
    assert mcq_tel.self_assessed_completed is False

    self_tel = telemetry_u1[pi_self.identifier]
    assert self_tel.total_attempts == 1
    assert self_tel.objective_attempts_count == 0
    assert self_tel.correct_attempts == 0
    assert self_tel.self_assessed_attempts_count == 1
    assert self_tel.self_assessed_completed is True
    assert self_tel.latest_attempt_outcome == PracticeOutcome.SELF_COMPLETED
    assert self_tel.latest_attempt_is_objectively_evaluable is False
    assert self_tel.latest_objective_outcome is None

    # Candidate isolation: u2 only sees pi_unattempted
    telemetry_u2 = repo.fetch_candidate_practice_telemetry(
        u2.id, [pi_mcq_v2.identifier, pi_self.identifier, pi_unattempted.identifier]
    )
    assert set(telemetry_u2.keys()) == {pi_unattempted.identifier}
    assert telemetry_u2[pi_unattempted.identifier].correct_attempts == 1


def test_preparation_catalog_repository_sqlite_and_query_bounds(tmp_path: Path) -> None:
    db, engine = _sqlite_session(tmp_path)
    try:
        ctx = _seed_preparation_dataset(db)
        _assert_preparation_catalog_behavior(db, ctx)

        u1: User = ctx["u1"]  # type: ignore[assignment]
        skill_py: Skill = ctx["skill_py"]  # type: ignore[assignment]
        skill_sql: Skill = ctx["skill_sql"]  # type: ignore[assignment]
        topic_shared: Topic = ctx["topic_shared"]  # type: ignore[assignment]
        topic_py_only: Topic = ctx["topic_py_only"]  # type: ignore[assignment]
        lo_async: LearningObjective = ctx["lo_async"]  # type: ignore[assignment]
        pi_mcq_v2: PracticeItem = ctx["pi_mcq_v2"]  # type: ignore[assignment]
        pi_self: PracticeItem = ctx["pi_self"]  # type: ignore[assignment]

        repo = PreparationCatalogRepository(db)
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
            repo.resolve_skill_mappings([skill_py.id, skill_sql.id])
            assert len(executed_queries) <= 3

            executed_queries.clear()
            repo.fetch_preparation_resources(
                [topic_shared.id, topic_py_only.id], [lo_async.id]
            )
            assert len(executed_queries) <= 3

            executed_queries.clear()
            repo.fetch_candidate_practice_telemetry(
                u1.id, [pi_mcq_v2.identifier, pi_self.identifier]
            )
            assert len(executed_queries) <= 1
        finally:
            event.remove(engine, "before_cursor_execute", _count_query)
    finally:
        db.close()
        engine.dispose()


def test_preparation_catalog_repository_live_postgres_parity(
    postgres_url: str,
) -> None:
    harness = PostgresSchemaHarness(postgres_url, schema_prefix="test_prep_cat_")
    try:
        session_factory = harness.setup(use_alembic=True)
        with session_factory() as db:
            ctx = _seed_preparation_dataset(db)
            _assert_preparation_catalog_behavior(db, ctx)
    finally:
        harness.teardown()
