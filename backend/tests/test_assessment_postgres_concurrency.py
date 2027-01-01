import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.models.assessment_definition import (
    AssessmentDefinition,
    AssessmentDifficulty,
    AssessmentType,
)
from app.models.assessment_task import TaskType
from app.models.evaluation_rubric import EvaluationMode
from app.schemas.assessment import (
    AssessmentDefinitionCreate,
    AssessmentTaskCreate,
    EvaluationRubricCreate,
    RubricCriterionSchema,
)
from app.services.assessment_catalog_service import AssessmentCatalogService
from tests.postgres_harness import PostgresSchemaHarness


def test_alembic_migrations_001_to_019_clean_postgres_schema(
    postgres_url: str,
) -> None:
    """Verify all Alembic migrations apply cleanly from scratch on PostgreSQL."""
    harness = PostgresSchemaHarness(postgres_url, schema_prefix="test_alembic_")
    session_factory = harness.setup(use_alembic=True)
    try:
        with session_factory() as session:
            service = AssessmentCatalogService(session)
            defn = service.create_definition(
                AssessmentDefinitionCreate(
                    identifier=f"pg-alembic-{uuid.uuid4().hex[:8]}",
                    title="Alembic PG Smoke",
                    description="Verify clean Alembic schema supports authoring.",
                    assessment_type=AssessmentType.CONCEPTUAL_KNOWLEDGE,
                    difficulty=AssessmentDifficulty.BEGINNER,
                    tasks=[
                        AssessmentTaskCreate(
                            identifier="t1",
                            order_index=0,
                            title="MCQ 1",
                            task_type=TaskType.MULTIPLE_CHOICE,
                            prompt="Select one",
                            rubric=EvaluationRubricCreate(
                                evaluation_mode=EvaluationMode.AUTOMATED,
                                criteria=[
                                    RubricCriterionSchema(
                                        criterion_id="c1",
                                        name="Correctness",
                                        description="Exact match.",
                                    )
                                ],
                                rubric_metadata={"correct_option_ids": ["a"]},
                            ),
                        )
                    ],
                )
            )
            published = service.publish_assessment(defn.id)
            assert published.version == 1
    finally:
        harness.teardown()


def test_postgres_concurrent_create_definition_serializes_versions(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    """
    Genuine multi-connection PostgreSQL concurrency test: N threads concurrently
    call create_definition() for the same identifier behind a barrier.
    pg_advisory_xact_lock must serialize version allocation to 1..N with zero errors.
    """
    worker_count = 6
    identifier = f"pg-conc-create-{uuid.uuid4().hex[:8]}"
    barrier = threading.Barrier(worker_count)

    def _worker(idx: int) -> int:
        with postgres_session_factory() as session:
            service = AssessmentCatalogService(session)
            barrier.wait(timeout=15)
            created = service.create_definition(
                AssessmentDefinitionCreate(
                    identifier=identifier,
                    title=f"Concurrent Create {idx}",
                    description="Testing pg_advisory_xact_lock serialization.",
                    assessment_type=AssessmentType.CONCEPTUAL_KNOWLEDGE,
                    difficulty=AssessmentDifficulty.INTERMEDIATE,
                )
            )
            return created.version

    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        versions = list(pool.map(_worker, range(worker_count)))

    assert sorted(versions) == list(range(1, worker_count + 1))

    with postgres_session_factory() as verify_db:
        persisted_versions = (
            verify_db.execute(
                select(AssessmentDefinition.version)
                .where(AssessmentDefinition.identifier == identifier)
                .order_by(AssessmentDefinition.version.asc())
            )
            .scalars()
            .all()
        )
        assert persisted_versions == list(range(1, worker_count + 1))


def test_postgres_concurrent_create_revision_serializes_versions(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    """
    Genuine multi-connection PostgreSQL concurrency test: N threads concurrently
    call create_revision() from the same published v1 definition behind a barrier.
    """
    identifier = f"pg-conc-rev-{uuid.uuid4().hex[:8]}"
    with postgres_session_factory() as seed_db:
        seed_service = AssessmentCatalogService(seed_db)
        v1 = seed_service.create_definition(
            AssessmentDefinitionCreate(
                identifier=identifier,
                title="Base Published v1",
                description="Source definition for concurrent revision cloning.",
                assessment_type=AssessmentType.CONCEPTUAL_KNOWLEDGE,
                difficulty=AssessmentDifficulty.BEGINNER,
                tasks=[
                    AssessmentTaskCreate(
                        identifier="q1",
                        order_index=0,
                        title="Question 1",
                        task_type=TaskType.MULTIPLE_CHOICE,
                        prompt="Choose best option",
                        rubric=EvaluationRubricCreate(
                            evaluation_mode=EvaluationMode.AUTOMATED,
                            criteria=[
                                RubricCriterionSchema(
                                    criterion_id="accuracy",
                                    name="Accuracy",
                                    description="Matches answer key.",
                                )
                            ],
                            rubric_metadata={"correct_option_ids": ["a"]},
                        ),
                    )
                ],
            )
        )
        seed_service.publish_assessment(v1.id)
        v1_id = v1.id

    worker_count = 6
    barrier = threading.Barrier(worker_count)

    def _worker(_idx: int) -> tuple[int, int]:
        with postgres_session_factory() as session:
            service = AssessmentCatalogService(session)
            barrier.wait(timeout=15)
            rev = service.create_revision(v1_id)
            return rev.version, len(rev.tasks)

    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        results = list(pool.map(_worker, range(worker_count)))

    versions = [ver for ver, _task_cnt in results]
    task_counts = [task_cnt for _ver, task_cnt in results]
    assert sorted(versions) == list(range(2, worker_count + 2))
    assert all(cnt == 1 for cnt in task_counts)


def test_postgres_mixed_concurrent_create_and_revision_serializes_versions(
    postgres_session_factory: sessionmaker[Session],
) -> None:
    """
    Mixed concurrent create_definition() and create_revision() calls for the same
    identifier must share the same per-identifier advisory lock and allocate contiguous versions.
    """
    identifier = f"pg-conc-mix-{uuid.uuid4().hex[:8]}"
    with postgres_session_factory() as seed_db:
        seed_service = AssessmentCatalogService(seed_db)
        v1 = seed_service.create_definition(
            AssessmentDefinitionCreate(
                identifier=identifier,
                title="Base Published v1",
                description="Source for mixed concurrent version allocation.",
                assessment_type=AssessmentType.CONCEPTUAL_KNOWLEDGE,
                difficulty=AssessmentDifficulty.BEGINNER,
                tasks=[
                    AssessmentTaskCreate(
                        identifier="q1",
                        order_index=0,
                        title="Question 1",
                        task_type=TaskType.MULTIPLE_CHOICE,
                        prompt="Choose best option",
                        rubric=EvaluationRubricCreate(
                            evaluation_mode=EvaluationMode.AUTOMATED,
                            criteria=[
                                RubricCriterionSchema(
                                    criterion_id="accuracy",
                                    name="Accuracy",
                                    description="Matches answer key.",
                                )
                            ],
                            rubric_metadata={"correct_option_ids": ["a"]},
                        ),
                    )
                ],
            )
        )
        seed_service.publish_assessment(v1.id)
        v1_id = v1.id

    worker_count = 6
    barrier = threading.Barrier(worker_count)

    def _worker(idx: int) -> int:
        with postgres_session_factory() as session:
            service = AssessmentCatalogService(session)
            barrier.wait(timeout=15)
            if idx % 2 == 0:
                defn = service.create_definition(
                    AssessmentDefinitionCreate(
                        identifier=identifier,
                        title=f"Mixed Create {idx}",
                        description="Concurrent create_definition.",
                        assessment_type=AssessmentType.CONCEPTUAL_KNOWLEDGE,
                        difficulty=AssessmentDifficulty.BEGINNER,
                    )
                )
                return defn.version
            rev = service.create_revision(v1_id)
            return rev.version

    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        versions = list(pool.map(_worker, range(worker_count)))

    assert sorted(versions) == list(range(2, worker_count + 2))
