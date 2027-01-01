import uuid

import pytest
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.models.assessment_definition import (
    AssessmentDifficulty,
    AssessmentStatus,
    AssessmentType,
)
from app.models.assessment_task import TaskType
from app.models.competency import Competency, CompetencyDimension
from app.models.evaluation_rubric import EvaluationMode
from app.models.skill import Skill
from app.schemas.assessment import (
    AssessmentDefinitionCreate,
    AssessmentDefinitionUpdate,
    AssessmentTaskCreate,
    AssessmentTaskReorderRequest,
    AssessmentTaskUpdate,
    EvaluationRubricCreate,
    RubricCriterionSchema,
)
from app.services.assessment_catalog_service import (
    AssessmentCatalogService,
    AssessmentConflictError,
    AssessmentImmutableError,
    AssessmentValidationError,
)


def _seed_skill_and_competency(
    db: Session, *, skill_name: str, comp_identifier: str
) -> tuple[Skill, Competency]:
    skill = Skill(
        canonical_name=skill_name,
        category="Programming",
        aliases=[],
    )
    db.add(skill)
    db.flush()

    comp = Competency(
        skill_id=skill.id,
        identifier=comp_identifier,
        name=f"{skill_name} Competency",
        description="Evaluatable engineering competency.",
        dimension=CompetencyDimension.PRACTICAL_IMPLEMENTATION,
        is_active=True,
    )
    db.add(comp)
    db.commit()
    db.refresh(skill)
    db.refresh(comp)
    return skill, comp


def _sample_rubric(
    mode: EvaluationMode = EvaluationMode.RUBRIC_MANUAL,
) -> EvaluationRubricCreate:
    return EvaluationRubricCreate(
        evaluation_mode=mode,
        criteria=[
            RubricCriterionSchema(
                criterion_id="correctness",
                name="Correctness",
                description="Passes hidden assertions.",
                guidelines=["Handles edge cases"],
            )
        ],
        rubric_metadata={"hidden_tests": ["assert solve(1) == 1"]},
    )


def _sample_task(
    *,
    identifier: str,
    order_index: int,
    competency_id: uuid.UUID | None = None,
    with_rubric: bool = True,
) -> AssessmentTaskCreate:
    return AssessmentTaskCreate(
        identifier=identifier,
        order_index=order_index,
        title=f"Title {identifier}",
        task_type=TaskType.CODING,
        prompt=f"Prompt for {identifier}",
        payload={
            "language": "python",
            "starter_code": "pass",
            "internal_note": "secret",
        },
        task_metadata={"estimated_time_minutes": 15, "author_hint": "private"},
        competency_id=competency_id,
        rubric=_sample_rubric() if with_rubric else None,
    )


def test_authoring_list_all_statuses_filters_pagination_and_detail(
    db: Session,
) -> None:
    skill_py, comp_py = _seed_skill_and_competency(
        db, skill_name="Python", comp_identifier="comp-py-author"
    )
    _skill_go, comp_go = _seed_skill_and_competency(
        db, skill_name="Go", comp_identifier="comp-go-author"
    )
    service = AssessmentCatalogService(db)

    uid = uuid.uuid4().hex[:8]
    # Create v1 published + v2 draft for assess-alpha, and v1 deprecated for assess-beta
    v1 = service.create_definition(
        AssessmentDefinitionCreate(
            identifier=f"assess-alpha-{uid}",
            title="Alpha Assessment",
            description=f"Concurrency and async patterns. [{uid}]",
            assessment_type=AssessmentType.PRACTICAL_CODING,
            difficulty=AssessmentDifficulty.INTERMEDIATE,
            duration_minutes=45,
            tasks=[
                _sample_task(identifier="t1", order_index=0, competency_id=comp_py.id)
            ],
        )
    )
    service.publish_assessment(v1.id)

    v2_draft = service.create_revision(v1.id)

    beta = service.create_definition(
        AssessmentDefinitionCreate(
            identifier=f"assess-beta-{uid}",
            title="Beta Systems",
            description=f"Distributed systems design. [{uid}]",
            assessment_type=AssessmentType.SYSTEM_DESIGN,
            difficulty=AssessmentDifficulty.ADVANCED,
            duration_minutes=60,
            tasks=[
                _sample_task(identifier="b1", order_index=0, competency_id=comp_go.id),
                _sample_task(identifier="b2", order_index=1, competency_id=comp_go.id),
            ],
        )
    )
    service.publish_assessment(beta.id)
    service.deprecate_assessment(beta.id)

    # All statuses returned in deterministic order: identifier ASC, version DESC
    all_items, total_all = service.list_definitions_for_authoring(
        search=uid, limit=10, offset=0
    )
    assert total_all == 3
    assert [(i.identifier, i.version, i.status, i.task_count) for i in all_items] == [
        (f"assess-alpha-{uid}", 2, AssessmentStatus.DRAFT, 1),
        (f"assess-alpha-{uid}", 1, AssessmentStatus.PUBLISHED, 1),
        (f"assess-beta-{uid}", 1, AssessmentStatus.DEPRECATED, 2),
    ]

    # Pagination preserves total count
    page, total_page = service.list_definitions_for_authoring(
        search=uid, limit=1, offset=1
    )
    assert total_page == 3
    assert len(page) == 1
    assert page[0].id == v1.id

    # Filters: status, skill_id, search
    drafts, draft_total = service.list_definitions_for_authoring(
        status=AssessmentStatus.DRAFT, search=uid
    )
    assert draft_total == 1 and drafts[0].id == v2_draft.id

    py_items, py_total = service.list_definitions_for_authoring(skill_id=skill_py.id)
    assert py_total == 2

    search_items, search_total = service.list_definitions_for_authoring(
        search="DISTRIBUTED"
    )
    assert search_total == 1 and search_items[0].id == beta.id

    # Authoring detail includes unredacted payload, task_metadata, and private rubric
    detail = service.get_definition_for_authoring(v2_draft.id)
    assert detail.status == AssessmentStatus.DRAFT
    assert len(detail.tasks) == 1
    assert detail.tasks[0].payload["internal_note"] == "secret"
    assert detail.tasks[0].task_metadata["author_hint"] == "private"
    assert detail.tasks[0].rubric is not None
    assert detail.tasks[0].rubric.rubric_metadata == {
        "hidden_tests": ["assert solve(1) == 1"]
    }


def test_patch_omitted_vs_explicit_null_nullable_clearing_and_whitespace(
    db: Session,
) -> None:
    _skill, comp = _seed_skill_and_competency(
        db, skill_name="Rust", comp_identifier="comp-rust-author"
    )
    service = AssessmentCatalogService(db)

    defn = service.create_definition(
        AssessmentDefinitionCreate(
            identifier="assess-patch",
            title="Initial Title",
            description="Initial Description",
            assessment_type=AssessmentType.PRACTICAL_CODING,
            difficulty=AssessmentDifficulty.BEGINNER,
            duration_minutes=30,
            tasks=[_sample_task(identifier="t1", order_index=0, competency_id=comp.id)],
        )
    )
    task = defn.tasks[0]

    # Omitted fields preserve existing values
    updated_def = service.update_draft_definition(
        defn.id, AssessmentDefinitionUpdate(title="Updated Title")
    )
    assert updated_def.title == "Updated Title"
    assert updated_def.description == "Initial Description"
    assert updated_def.duration_minutes == 30

    # Nullable duration_minutes can be explicitly cleared to None
    cleared_def = service.update_draft_definition(
        defn.id, AssessmentDefinitionUpdate(duration_minutes=None)
    )
    assert cleared_def.duration_minutes is None

    # Nullable competency_id can be explicitly cleared to None, while omitted preserves it
    updated_task = service.update_draft_task(
        task.id, AssessmentTaskUpdate(title="Updated Task")
    )
    assert updated_task.competency_id == comp.id

    cleared_task = service.update_draft_task(
        task.id, AssessmentTaskUpdate(competency_id=None)
    )
    assert cleared_task.competency_id is None

    # Explicit null on non-nullable fields rejected
    for bad_def in (
        {"title": None},
        {"description": None},
        {"assessment_type": None},
        {"difficulty": None},
        {"title": "   "},
        {"description": "\t\n"},
    ):
        with pytest.raises(ValidationError):
            AssessmentDefinitionUpdate(**bad_def)

    for bad_task in (
        {"title": None},
        {"order_index": None},
        {"task_type": None},
        {"prompt": None},
        {"payload": None},
        {"task_metadata": None},
        {"title": "   "},
        {"prompt": "  \n "},
    ):
        with pytest.raises(ValidationError):
            AssessmentTaskUpdate(**bad_task)


def test_duplicate_conflicts_and_atomic_task_reorder(db: Session) -> None:
    _skill, comp = _seed_skill_and_competency(
        db, skill_name="TypeScript", comp_identifier="comp-ts-author"
    )
    service = AssessmentCatalogService(db)

    defn = service.create_definition(
        AssessmentDefinitionCreate(
            identifier="assess-reorder",
            title="Reorder Test",
            description="Testing task conflicts and reordering.",
            assessment_type=AssessmentType.PRACTICAL_CODING,
            difficulty=AssessmentDifficulty.INTERMEDIATE,
            tasks=[
                _sample_task(identifier="task-a", order_index=0, competency_id=comp.id),
                _sample_task(identifier="task-b", order_index=1, competency_id=comp.id),
                _sample_task(identifier="task-c", order_index=2, competency_id=comp.id),
            ],
        )
    )
    t_a, t_b, t_c = sorted(defn.tasks, key=lambda t: t.order_index)

    # Duplicate task identifier -> AssessmentConflictError
    with pytest.raises(AssessmentConflictError):
        service.add_task_to_draft(
            defn.id, _sample_task(identifier="task-a", order_index=3)
        )

    # Duplicate order_index on add -> AssessmentConflictError
    with pytest.raises(AssessmentConflictError):
        service.add_task_to_draft(
            defn.id, _sample_task(identifier="task-d", order_index=1)
        )

    # Duplicate order_index on update -> AssessmentConflictError
    with pytest.raises(AssessmentConflictError):
        service.update_draft_task(t_a.id, AssessmentTaskUpdate(order_index=2))

    # Reorder request schema rejects duplicate IDs
    with pytest.raises(ValidationError):
        AssessmentTaskReorderRequest(task_ids=[t_a.id, t_a.id, t_c.id])

    # Service rejects incomplete or mismatched task sets
    with pytest.raises(AssessmentValidationError):
        service.reorder_draft_tasks(defn.id, [t_a.id, t_b.id])
    with pytest.raises(AssessmentValidationError):
        service.reorder_draft_tasks(defn.id, [t_a.id, t_b.id, uuid.uuid4()])

    # Atomic swap: [t_c, t_a, t_b] -> order_index 0, 1, 2
    reordered = service.reorder_draft_tasks(defn.id, [t_c.id, t_a.id, t_b.id])
    assert [(t.identifier, t.order_index) for t in reordered] == [
        ("task-c", 0),
        ("task-a", 1),
        ("task-b", 2),
    ]

    # Publish & verify idempotency and reorder immutability
    pub_1 = service.publish_assessment(defn.id)
    pub_2 = service.publish_assessment(defn.id)
    assert pub_1.id == pub_2.id
    assert pub_2.status == AssessmentStatus.PUBLISHED

    with pytest.raises(AssessmentImmutableError):
        service.reorder_draft_tasks(defn.id, [t_a.id, t_b.id, t_c.id])


def test_revision_cloning_and_source_isolation(db: Session) -> None:
    _skill, comp = _seed_skill_and_competency(
        db, skill_name="Java", comp_identifier="comp-java-author"
    )
    service = AssessmentCatalogService(db)

    v1 = service.create_definition(
        AssessmentDefinitionCreate(
            identifier="assess-rev",
            title="Java v1",
            description="Original description.",
            assessment_type=AssessmentType.CONCEPTUAL_KNOWLEDGE,
            difficulty=AssessmentDifficulty.INTERMEDIATE,
            tasks=[_sample_task(identifier="j1", order_index=0, competency_id=comp.id)],
        )
    )
    service.publish_assessment(v1.id)

    v2 = service.create_revision(v1.id)
    assert v2.version == 2
    assert v2.status == AssessmentStatus.DRAFT
    assert len(v2.tasks) == 1

    # Mutate v2 metadata, task, and rubric
    service.update_draft_definition(v2.id, AssessmentDefinitionUpdate(title="Java v2"))
    v2_task = v2.tasks[0]
    service.update_draft_task(
        v2_task.id, AssessmentTaskUpdate(prompt="Updated v2 prompt")
    )
    service.set_task_rubric(
        v2_task.id, _sample_rubric(EvaluationMode.RUBRIC_SEMI_AUTOMATED)
    )

    # Verify v1 remains completely unchanged
    v1_detail = service.get_definition_for_authoring(v1.id)
    assert v1_detail.title == "Java v1"
    assert v1_detail.tasks[0].prompt == "Prompt for j1"
    assert v1_detail.tasks[0].rubric is not None
    assert v1_detail.tasks[0].rubric.evaluation_mode == EvaluationMode.RUBRIC_MANUAL


def test_version_lock_key_normalization_and_acquisition_order(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Verifies (via mocked PostgreSQL dialect) that create_definition and create_revision
    acquire pg_advisory_xact_lock with a deterministic normalized key BEFORE get_max_version.
    Note: This validates lock-call ordering and key determinism; actual multi-connection
    PostgreSQL lock contention requires a live PostgreSQL server.
    """
    service = AssessmentCatalogService(db)
    assert service._version_lock_key("  assess-lock  ") == service._version_lock_key(
        "assess-lock"
    )

    events: list[tuple[str, object]] = []

    orig_execute = db.execute
    orig_get_max = service.definition_repo.get_max_version

    def _spy_execute(statement, *args, **kwargs):  # type: ignore[no-untyped-def]
        sql_text = str(statement)
        if "pg_advisory_xact_lock" in sql_text:
            params = args[0] if args else kwargs.get("params")
            events.append(("lock", params))
            return None
        return orig_execute(statement, *args, **kwargs)

    def _spy_get_max(identifier: str) -> int:
        events.append(("get_max_version", identifier))
        return orig_get_max(identifier)

    real_bind = db.get_bind()
    monkeypatch.setattr(real_bind.dialect, "name", "postgresql")
    monkeypatch.setattr(db, "execute", _spy_execute)
    monkeypatch.setattr(service.definition_repo, "get_max_version", _spy_get_max)

    v1 = service.create_definition(
        AssessmentDefinitionCreate(
            identifier="assess-lock",
            title="Lock Test v1",
            description="Testing advisory lock order.",
            assessment_type=AssessmentType.CONCEPTUAL_KNOWLEDGE,
            difficulty=AssessmentDifficulty.BEGINNER,
        )
    )
    expected_key = service._version_lock_key("assess-lock")
    assert events == [
        ("lock", {"lock_key": expected_key}),
        ("get_max_version", "assess-lock"),
    ]

    events.clear()
    v2 = service.create_revision(v1.id)
    assert v2.version == 2
    assert events == [
        ("lock", {"lock_key": expected_key}),
        ("get_max_version", "assess-lock"),
    ]


def test_version_uniqueness_conflict_vs_unrelated_integrity_error(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import IntegrityError

    service = AssessmentCatalogService(db)
    service.create_definition(
        AssessmentDefinitionCreate(
            identifier="assess-conflict",
            title="Conflict Test v1",
            description="Testing conflict classification.",
            assessment_type=AssessmentType.CONCEPTUAL_KNOWLEDGE,
            difficulty=AssessmentDifficulty.BEGINNER,
        )
    )

    # Simulate stale max_version read colliding on (identifier, version=1) -> AssessmentConflictError
    monkeypatch.setattr(service.definition_repo, "get_max_version", lambda _ident: 0)
    with pytest.raises(AssessmentConflictError):
        service.create_definition(
            AssessmentDefinitionCreate(
                identifier="assess-conflict",
                title="Conflict Test dup",
                description="Should fail with AssessmentConflictError.",
                assessment_type=AssessmentType.CONCEPTUAL_KNOWLEDGE,
                difficulty=AssessmentDifficulty.BEGINNER,
            )
        )

    # Re-create v1 in a fresh transaction after rollback above, then test create_revision conflict
    v1_rev = service.create_definition(
        AssessmentDefinitionCreate(
            identifier="assess-conflict-rev",
            title="Conflict Rev v1",
            description="Testing revision conflict classification.",
            assessment_type=AssessmentType.CONCEPTUAL_KNOWLEDGE,
            difficulty=AssessmentDifficulty.BEGINNER,
        )
    )
    with pytest.raises(AssessmentConflictError):
        service.create_revision(v1_rev.id)

    # Unrelated IntegrityError (e.g. CHECK/FK violation) must propagate, not become AssessmentConflictError
    def _raise_unrelated_integrity() -> None:
        raise IntegrityError(
            "INSERT INTO assessment_definitions ...",
            {},
            Exception(
                "CHECK constraint failed: ck_assessment_definitions_title_not_empty"
            ),
        )

    monkeypatch.setattr(db, "commit", _raise_unrelated_integrity)
    with pytest.raises(IntegrityError):
        service.create_definition(
            AssessmentDefinitionCreate(
                identifier="assess-unrelated-err",
                title="Valid Title",
                description="Valid description.",
                assessment_type=AssessmentType.CONCEPTUAL_KNOWLEDGE,
                difficulty=AssessmentDifficulty.BEGINNER,
            )
        )


def test_evaluator_compatibility_enforced_across_authoring_and_publish(
    db: Session,
) -> None:
    from app.models.evaluation_rubric import EvaluationRubric

    service = AssessmentCatalogService(db)

    # 1. Valid: MULTIPLE_CHOICE with AUTOMATED, RUBRIC_MANUAL, and RUBRIC_SEMI_AUTOMATED (matching ID)
    valid_mcq_def = service.create_definition(
        AssessmentDefinitionCreate(
            identifier=f"compat-mcq-{uuid.uuid4().hex[:8]}",
            title="Compat MCQ",
            description="Valid MCQ compatibility.",
            assessment_type=AssessmentType.CONCEPTUAL_KNOWLEDGE,
            difficulty=AssessmentDifficulty.BEGINNER,
            tasks=[
                AssessmentTaskCreate(
                    identifier="mcq-auto",
                    order_index=0,
                    title="MCQ Auto",
                    task_type=TaskType.MULTIPLE_CHOICE,
                    prompt="Pick one",
                    rubric=_sample_rubric(EvaluationMode.AUTOMATED),
                ),
                AssessmentTaskCreate(
                    identifier="mcq-semi",
                    order_index=1,
                    title="MCQ Semi",
                    task_type=TaskType.MULTIPLE_CHOICE,
                    prompt="Pick and explain",
                    rubric=EvaluationRubricCreate(
                        evaluation_mode=EvaluationMode.RUBRIC_SEMI_AUTOMATED,
                        criteria=[
                            RubricCriterionSchema(
                                criterion_id="correctness",
                                name="Correctness",
                                description="Auto-graded MCQ criterion.",
                            )
                        ],
                        rubric_metadata={"automated_criterion_ids": ["correctness"]},
                    ),
                ),
            ],
        )
    )
    published = service.publish_assessment(valid_mcq_def.id)
    assert published.status == AssessmentStatus.PUBLISHED

    # 2. _add_task_internal via create_definition / add_task_to_draft rejects non-MCQ + AUTOMATED
    for bad_type in (TaskType.CODING, TaskType.CODE_ANALYSIS, TaskType.FREE_RESPONSE):
        with pytest.raises(AssessmentValidationError, match="not supported"):
            service.create_definition(
                AssessmentDefinitionCreate(
                    identifier=f"compat-bad-{uuid.uuid4().hex[:8]}",
                    title="Bad Inline",
                    description="Invalid mode.",
                    assessment_type=AssessmentType.PRACTICAL_CODING,
                    difficulty=AssessmentDifficulty.BEGINNER,
                    tasks=[
                        AssessmentTaskCreate(
                            identifier="bad-inline",
                            order_index=0,
                            title="Bad Inline",
                            task_type=bad_type,
                            prompt="Solve",
                            rubric=_sample_rubric(EvaluationMode.AUTOMATED),
                        )
                    ],
                )
            )

    draft = service.create_definition(
        AssessmentDefinitionCreate(
            identifier=f"compat-draft-{uuid.uuid4().hex[:8]}",
            title="Compat Draft",
            description="Testing draft paths.",
            assessment_type=AssessmentType.PRACTICAL_CODING,
            difficulty=AssessmentDifficulty.INTERMEDIATE,
        )
    )
    coding_task = service.add_task_to_draft(
        draft.id,
        _sample_task(identifier="coding-1", order_index=0, with_rubric=False),
    )

    # 3. set_task_rubric rejects CODING + AUTOMATED and CODING + RUBRIC_SEMI_AUTOMATED with automated criteria
    with pytest.raises(AssessmentValidationError, match="AUTOMATED"):
        service.set_task_rubric(
            coding_task.id, _sample_rubric(EvaluationMode.AUTOMATED)
        )

    with pytest.raises(AssessmentValidationError, match="automated criteria"):
        service.set_task_rubric(
            coding_task.id,
            EvaluationRubricCreate(
                evaluation_mode=EvaluationMode.RUBRIC_SEMI_AUTOMATED,
                criteria=[
                    RubricCriterionSchema(
                        criterion_id="auto_c1",
                        name="Auto",
                        description="Not supported for CODING.",
                    )
                ],
                rubric_metadata={"automated_criterion_ids": ["auto_c1"]},
            ),
        )

    # CODING + RUBRIC_SEMI_AUTOMATED with 0 automated criteria is allowed
    service.set_task_rubric(
        coding_task.id, _sample_rubric(EvaluationMode.RUBRIC_SEMI_AUTOMATED)
    )

    # 4. update_draft_task rejects changing MULTIPLE_CHOICE + AUTOMATED task to CODING
    mcq_task = service.add_task_to_draft(
        draft.id,
        AssessmentTaskCreate(
            identifier="mcq-switch",
            order_index=1,
            title="MCQ Switch",
            task_type=TaskType.MULTIPLE_CHOICE,
            prompt="Choose",
            rubric=_sample_rubric(EvaluationMode.AUTOMATED),
        ),
    )
    with pytest.raises(AssessmentValidationError, match="not supported"):
        service.update_draft_task(
            mcq_task.id, AssessmentTaskUpdate(task_type=TaskType.CODING)
        )

    # 5. publish_assessment rejects a persisted inconsistent (CODING + AUTOMATED) definition
    inconsistent_def = service.create_definition(
        AssessmentDefinitionCreate(
            identifier=f"compat-persisted-{uuid.uuid4().hex[:8]}",
            title="Persisted Inconsistent",
            description="Bypassed authoring via direct ORM insert.",
            assessment_type=AssessmentType.PRACTICAL_CODING,
            difficulty=AssessmentDifficulty.BEGINNER,
        )
    )
    persisted_task = service.add_task_to_draft(
        inconsistent_def.id,
        _sample_task(identifier="persisted-coding", order_index=0, with_rubric=False),
    )
    db.add(
        EvaluationRubric(
            task_id=persisted_task.id,
            evaluation_mode=EvaluationMode.AUTOMATED,
            criteria=[],
            rubric_metadata={},
        )
    )
    db.commit()

    with pytest.raises(AssessmentValidationError, match="not supported"):
        service.publish_assessment(inconsistent_def.id)


def test_invalid_rubric_compatibility_leaves_no_committed_partial_records_on_rollback(
    db: Session,
) -> None:
    from sqlalchemy import select

    from app.models.assessment_definition import AssessmentDefinition
    from app.models.assessment_task import AssessmentTask
    from app.models.evaluation_rubric import EvaluationRubric

    service = AssessmentCatalogService(db)
    def_ident = f"tx-safety-def-{uuid.uuid4().hex[:8]}"

    # 1. create_definition with valid task 1 + incompatible task 2 -> AssessmentValidationError
    with pytest.raises(AssessmentValidationError, match="not supported"):
        service.create_definition(
            AssessmentDefinitionCreate(
                identifier=def_ident,
                title="Tx Safety Def",
                description="Must not partially persist on rollback.",
                assessment_type=AssessmentType.PRACTICAL_CODING,
                difficulty=AssessmentDifficulty.BEGINNER,
                tasks=[
                    _sample_task(identifier="valid-t1", order_index=0),
                    AssessmentTaskCreate(
                        identifier="invalid-t2",
                        order_index=1,
                        title="Invalid Coding Auto",
                        task_type=TaskType.CODING,
                        prompt="Solve",
                        rubric=_sample_rubric(EvaluationMode.AUTOMATED),
                    ),
                ],
            )
        )
    db.rollback()

    with Session(bind=db.get_bind()) as check_db:
        assert (
            check_db.execute(
                select(AssessmentDefinition).where(
                    AssessmentDefinition.identifier == def_ident
                )
            ).scalar_one_or_none()
            is None
        )
        assert (
            check_db.execute(
                select(AssessmentTask).where(
                    AssessmentTask.identifier.in_(["valid-t1", "invalid-t2"])
                )
            )
            .scalars()
            .all()
            == []
        )

    # 2. add_task_to_draft with incompatible rubric -> AssessmentValidationError, 0 tasks persisted
    draft_ident = f"tx-safety-draft-{uuid.uuid4().hex[:8]}"
    draft = service.create_definition(
        AssessmentDefinitionCreate(
            identifier=draft_ident,
            title="Tx Safety Draft",
            description="Draft before invalid add_task_to_draft.",
            assessment_type=AssessmentType.PRACTICAL_CODING,
            difficulty=AssessmentDifficulty.BEGINNER,
        )
    )
    draft_id = draft.id

    with pytest.raises(AssessmentValidationError, match="not supported"):
        service.add_task_to_draft(
            draft_id,
            AssessmentTaskCreate(
                identifier="bad-added-task",
                order_index=0,
                title="Bad Added Task",
                task_type=TaskType.CODING,
                prompt="Solve",
                rubric=_sample_rubric(EvaluationMode.AUTOMATED),
            ),
        )
    db.rollback()

    persisted_tasks = (
        db.execute(
            select(AssessmentTask).where(
                AssessmentTask.assessment_definition_id == draft_id
            )
        )
        .scalars()
        .all()
    )
    persisted_rubrics = (
        db.execute(
            select(EvaluationRubric)
            .join(AssessmentTask, AssessmentTask.id == EvaluationRubric.task_id)
            .where(AssessmentTask.assessment_definition_id == draft_id)
        )
        .scalars()
        .all()
    )
    assert persisted_tasks == []
    assert persisted_rubrics == []
