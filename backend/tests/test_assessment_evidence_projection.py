import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.assessment_definition import (
    AssessmentDefinition,
    AssessmentDifficulty,
    AssessmentStatus,
    AssessmentType,
)
from app.models.assessment_task import AssessmentTask, TaskType
from app.models.candidate_skill import CandidateSkill, CandidateSkillEvidence
from app.models.competency import Competency, CompetencyDimension
from app.models.evaluation import (
    CriterionDetermination,
    CriterionEvaluation,
    EvaluationRun,
    EvaluationRunStatus,
    ManualCriterionReview,
    ManualReview,
    ManualReviewStatus,
    ParticipationStatus,
    ReviewAssignmentStatus,
    TaskEvaluation,
)
from app.models.evaluation_rubric import EvaluationMode, EvaluationRubric
from app.models.evidence_item import EvidenceItem, EvidenceType
from app.models.evidence_source import (
    AccessMode,
    EvidenceSource,
    EvidenceSourceStatus,
    EvidenceSourceType,
)
from app.models.skill import Skill
from app.models.task_submission import TaskSubmission
from app.models.user import User
from app.models.verification_result import (
    VerificationOutcome,
    VerificationResult,
    VerificationType,
)
from app.services.assessment_evidence_projection_service import (
    AssessmentEvidenceProjectionService,
    AssessmentProjectionError,
)


def _create_user(db: Session, *, role: str = "user") -> User:
    user = User(
        email=f"proj_{uuid.uuid4().hex[:8]}@nextround.in",
        name="Projection Candidate",
        hashed_password="pw",
        role=role,
        is_active=True,
    )
    db.add(user)
    db.flush()
    return user


def _create_skill_and_competency(
    db: Session,
    *,
    dimension: CompetencyDimension = CompetencyDimension.PRACTICAL_IMPLEMENTATION,
) -> tuple[Skill, Competency]:
    suffix = uuid.uuid4().hex[:8]
    skill = Skill(
        canonical_name=f"Python_{suffix}",
        category="BACKEND",
    )
    db.add(skill)
    db.flush()

    comp = Competency(
        skill_id=skill.id,
        identifier=f"py-comp-{suffix}",
        name=f"Python Competency {suffix}",
        dimension=dimension,
        description="Evaluates Python capability",
    )
    db.add(comp)
    db.flush()
    return skill, comp


def _create_definition_and_task(
    db: Session,
    *,
    competency_id: uuid.UUID | None,
    task_type: TaskType = TaskType.MULTIPLE_CHOICE,
    evaluation_mode: EvaluationMode = EvaluationMode.AUTOMATED,
    criteria: list[dict[str, object]] | None = None,
    rubric_metadata: dict[str, object] | None = None,
    order_index: int = 0,
    definition: AssessmentDefinition | None = None,
) -> tuple[AssessmentDefinition, AssessmentTask, EvaluationRubric]:
    suffix = uuid.uuid4().hex[:8]
    if definition is None:
        definition = AssessmentDefinition(
            identifier=f"assess-{suffix}",
            version=1,
            title="Backend Assessment",
            description="Test assessment",
            assessment_type=AssessmentType.CONCEPTUAL_KNOWLEDGE,
            difficulty=AssessmentDifficulty.INTERMEDIATE,
            status=AssessmentStatus.PUBLISHED,
        )
        db.add(definition)
        db.flush()

    task = AssessmentTask(
        assessment_definition_id=definition.id,
        competency_id=competency_id,
        identifier=f"task-{suffix}",
        title="Task Title",
        task_type=task_type,
        order_index=order_index,
        prompt="Solve this task.",
        payload={"prompt": "Solve this task."},
    )
    db.add(task)
    db.flush()

    rubric = EvaluationRubric(
        task_id=task.id,
        evaluation_mode=evaluation_mode,
        criteria=criteria if criteria is not None else [{"id": "c1", "label": "C1"}],
        rubric_metadata=rubric_metadata
        if rubric_metadata is not None
        else {"correct_option_ids": ["a"], "secret_key": "do-not-leak"},
    )
    db.add(rubric)
    db.flush()
    return definition, task, rubric


def _create_attempt_and_run(
    db: Session,
    *,
    user_id: uuid.UUID,
    definition_id: uuid.UUID,
    run_number: int = 1,
    run_status: EvaluationRunStatus = EvaluationRunStatus.COMPLETED,
    attempt_status: AttemptStatus = AttemptStatus.EVALUATED,
) -> tuple[AssessmentAttempt, EvaluationRun]:
    attempt = AssessmentAttempt(
        user_id=user_id,
        assessment_definition_id=definition_id,
        status=attempt_status,
        attempt_number=1,
        submitted_at=datetime.now(UTC),
    )
    db.add(attempt)
    db.flush()

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition_id,
        run_number=run_number,
        status=run_status,
        evaluator_name="test-evaluator",
        evaluator_version="1.0",
        schema_version=1,
        rubric_snapshot_hash="rhash",
        submission_snapshot_hash="shash",
        completed_at=datetime.now(UTC)
        if run_status == EvaluationRunStatus.COMPLETED
        else None,
    )
    db.add(run)
    db.flush()
    return attempt, run


def _create_task_eval(
    db: Session,
    *,
    attempt: AssessmentAttempt,
    task: AssessmentTask,
    rubric: EvaluationRubric,
    run: EvaluationRun,
    participation_status: ParticipationStatus = ParticipationStatus.ATTEMPTED,
    is_automated_complete: bool = True,
    is_manual_complete: bool = True,
    assignment_status: ReviewAssignmentStatus = ReviewAssignmentStatus.FINALIZED,
) -> TaskEvaluation:
    submission = (
        db.query(TaskSubmission)
        .filter(
            TaskSubmission.attempt_id == attempt.id,
            TaskSubmission.task_id == task.id,
        )
        .first()
    )
    if submission is None:
        submission = TaskSubmission(
            attempt_id=attempt.id,
            task_id=task.id,
            assessment_definition_id=attempt.assessment_definition_id,
            submission_payload={"selected_option_ids": ["a"]},
        )
        db.add(submission)
        db.flush()

    te = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task.id,
        assessment_definition_id=attempt.assessment_definition_id,
        participation_status=participation_status,
        evaluation_mode=rubric.evaluation_mode,
        is_automated_complete=is_automated_complete,
        is_manual_complete=is_manual_complete,
        task_payload_snapshot=task.payload,
        rubric_criteria_snapshot=rubric.criteria,
        rubric_metadata_snapshot=rubric.rubric_metadata,
        submission_payload_snapshot=submission.submission_payload,
        evaluator_version="1.0",
        schema_version=1,
        assignment_status=assignment_status,
    )
    db.add(te)
    db.flush()
    return te


def test_project_automated_outcomes_and_privacy_allowlist(db: Session) -> None:
    candidate = _create_user(db)
    skill, comp = _create_skill_and_competency(
        db, dimension=CompetencyDimension.KNOWLEDGE
    )
    criteria = [{"id": "c1", "label": "C1"}, {"id": "c2", "label": "C2"}]
    definition, task, rubric = _create_definition_and_task(
        db,
        competency_id=comp.id,
        criteria=criteria,
        rubric_metadata={"correct_option_ids": ["a"], "private_note": "secret"},
    )
    attempt, run = _create_attempt_and_run(
        db, user_id=candidate.id, definition_id=definition.id
    )
    te = _create_task_eval(db, attempt=attempt, task=task, rubric=rubric, run=run)
    db.add_all(
        [
            CriterionEvaluation(
                task_evaluation_id=te.id,
                criterion_id="c1",
                determination=CriterionDetermination.MET,
                rationale="Correct",
                is_final=True,
            ),
            CriterionEvaluation(
                task_evaluation_id=te.id,
                criterion_id="c2",
                determination=CriterionDetermination.MET,
                rationale="Correct",
                is_final=True,
            ),
        ]
    )
    db.flush()

    service = AssessmentEvidenceProjectionService(db)
    result = service.project_completed_run(run.id)
    db.commit()

    assert result.projected_task_count == 1
    assert result.reused_task_count == 0
    assert result.skipped_unlinked_task_count == 0
    assert len(result.projected_item_ids) == 1
    assert len(result.verification_result_ids) == 1

    source = db.get(EvidenceSource, result.evidence_source_id)
    assert source is not None
    assert source.source_type == EvidenceSourceType.ASSESSMENT
    assert source.access_mode == AccessMode.INTERNAL
    assert source.access_status == EvidenceSourceStatus.AVAILABLE
    assert source.source_uri == f"nextround://assessments/attempts/{attempt.id}"

    item = db.get(EvidenceItem, result.projected_item_ids[0])
    assert item is not None
    assert item.evidence_type == EvidenceType.ASSESSMENT_RESULT
    assert item.source_locator == f"nextround://evaluations/runs/{run.id}/tasks/{te.id}"
    assert item.observed_data["outcome"] == "SUPPORTED"
    assert item.observed_data["competency_dimension"] == "KNOWLEDGE"
    assert item.observed_data["skill_id"] == str(skill.id)
    serialized = str(item.observed_data)
    assert "correct_option_ids" not in serialized
    assert "private_note" not in serialized

    vr = db.get(VerificationResult, result.verification_result_ids[0])
    assert vr is not None
    assert vr.verification_type == VerificationType.ASSESSMENT
    assert vr.outcome == VerificationOutcome.SUPPORTED

    cs = (
        db.query(CandidateSkill)
        .filter(
            CandidateSkill.user_id == candidate.id,
            CandidateSkill.skill_id == skill.id,
        )
        .one()
    )
    link = (
        db.query(CandidateSkillEvidence)
        .filter(
            CandidateSkillEvidence.candidate_skill_id == cs.id,
            CandidateSkillEvidence.evidence_item_id == item.id,
        )
        .one()
    )
    assert link is not None


@pytest.mark.parametrize(
    ("dets", "expected_outcome"),
    [
        (
            [CriterionDetermination.NOT_MET, CriterionDetermination.NOT_MET],
            VerificationOutcome.CONTRADICTED,
        ),
        (
            [CriterionDetermination.NOT_MET, CriterionDetermination.NOT_APPLICABLE],
            VerificationOutcome.CONTRADICTED,
        ),
        (
            [CriterionDetermination.MET, CriterionDetermination.NOT_MET],
            VerificationOutcome.INCONCLUSIVE,
        ),
        (
            [CriterionDetermination.MET, CriterionDetermination.PARTIALLY_MET],
            VerificationOutcome.INCONCLUSIVE,
        ),
        (
            [
                CriterionDetermination.NOT_EVALUATED,
                CriterionDetermination.NOT_APPLICABLE,
            ],
            VerificationOutcome.INCONCLUSIVE,
        ),
    ],
)
def test_deterministic_outcome_aggregation_matrix(
    db: Session,
    dets: list[CriterionDetermination],
    expected_outcome: VerificationOutcome,
) -> None:
    candidate = _create_user(db)
    _, comp = _create_skill_and_competency(db)
    criteria = [{"id": f"c{i}", "label": f"C{i}"} for i in range(len(dets))]
    definition, task, rubric = _create_definition_and_task(
        db, competency_id=comp.id, criteria=criteria
    )
    attempt, run = _create_attempt_and_run(
        db, user_id=candidate.id, definition_id=definition.id
    )
    te = _create_task_eval(db, attempt=attempt, task=task, rubric=rubric, run=run)
    for i, det in enumerate(dets):
        db.add(
            CriterionEvaluation(
                task_evaluation_id=te.id,
                criterion_id=f"c{i}",
                determination=det,
                rationale="Evaluated",
                is_final=True,
            )
        )
    db.flush()

    result = AssessmentEvidenceProjectionService(db).project_completed_run(run.id)
    db.commit()

    vr = db.get(VerificationResult, result.verification_result_ids[0])
    assert vr is not None
    assert vr.outcome == expected_outcome


def test_project_manual_uses_latest_submitted_revision_and_hides_private_notes(
    db: Session,
) -> None:
    candidate = _create_user(db)
    reviewer = _create_user(db, role="reviewer")
    _, comp = _create_skill_and_competency(
        db, dimension=CompetencyDimension.SYSTEM_DESIGN_TRADEOFFS
    )
    definition, task, rubric = _create_definition_and_task(
        db,
        competency_id=comp.id,
        task_type=TaskType.FREE_RESPONSE,
        evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
        criteria=[{"id": "c1", "label": "Design"}],
        rubric_metadata={"reviewer_notes": "internal rubric guidance"},
    )
    attempt, run = _create_attempt_and_run(
        db, user_id=candidate.id, definition_id=definition.id
    )
    te = _create_task_eval(db, attempt=attempt, task=task, rubric=rubric, run=run)

    # Older submitted revision: NOT_MET
    rev1 = ManualReview(
        task_evaluation_id=te.id,
        reviewer_id=reviewer.id,
        revision=1,
        status=ManualReviewStatus.SUBMITTED,
        submitted_at=datetime.now(UTC),
        internal_notes="old private note",
        candidate_feedback="old feedback",
    )
    db.add(rev1)
    db.flush()
    db.add(
        ManualCriterionReview(
            manual_review_id=rev1.id,
            criterion_id="c1",
            determination=CriterionDetermination.NOT_MET,
            reviewer_comments="old private comment",
        )
    )

    # Latest submitted revision: MET
    rev2 = ManualReview(
        task_evaluation_id=te.id,
        reviewer_id=reviewer.id,
        revision=2,
        status=ManualReviewStatus.SUBMITTED,
        submitted_at=datetime.now(UTC),
        internal_notes="secret reviewer internal note",
        candidate_feedback="candidate feedback should not be copied",
    )
    db.add(rev2)
    db.flush()
    db.add(
        ManualCriterionReview(
            manual_review_id=rev2.id,
            criterion_id="c1",
            determination=CriterionDetermination.MET,
            reviewer_comments="secret criterion comment",
        )
    )

    # Newer DRAFT revision (must be ignored)
    rev3_draft = ManualReview(
        task_evaluation_id=te.id,
        reviewer_id=reviewer.id,
        revision=3,
        status=ManualReviewStatus.DRAFT,
    )
    db.add(rev3_draft)
    db.flush()

    result = AssessmentEvidenceProjectionService(db).project_completed_run(run.id)
    db.commit()

    vr = db.get(VerificationResult, result.verification_result_ids[0])
    item = db.get(EvidenceItem, result.projected_item_ids[0])
    assert vr is not None
    assert item is not None
    assert vr.outcome == VerificationOutcome.SUPPORTED
    serialized = str(item.observed_data) + vr.explanation
    assert str(reviewer.id) not in serialized
    assert "secret reviewer internal note" not in serialized
    assert "secret criterion comment" not in serialized
    assert "candidate feedback should not be copied" not in serialized
    assert "internal rubric guidance" not in serialized


def test_project_semi_automated_and_zero_criterion_and_unlinked_tasks(
    db: Session,
) -> None:
    candidate = _create_user(db)
    reviewer = _create_user(db, role="reviewer")
    _, comp1 = _create_skill_and_competency(db)
    _, comp2 = _create_skill_and_competency(db)

    def1, task_semi, rubric_semi = _create_definition_and_task(
        db,
        competency_id=comp1.id,
        task_type=TaskType.MULTIPLE_CHOICE,
        evaluation_mode=EvaluationMode.RUBRIC_SEMI_AUTOMATED,
        criteria=[
            {"id": "auto_c", "label": "Auto", "evaluation_mode": "AUTOMATED"},
            {"id": "man_c", "label": "Manual"},
        ],
        rubric_metadata={"correct_option_ids": ["a"]},
        order_index=0,
    )
    _, task_zero, rubric_zero = _create_definition_and_task(
        db,
        competency_id=comp2.id,
        task_type=TaskType.FREE_RESPONSE,
        evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
        criteria=[],
        rubric_metadata={},
        order_index=1,
        definition=def1,
    )
    _, task_unlinked, rubric_unlinked = _create_definition_and_task(
        db,
        competency_id=None,
        task_type=TaskType.MULTIPLE_CHOICE,
        evaluation_mode=EvaluationMode.AUTOMATED,
        criteria=[{"id": "u1", "label": "U1"}],
        order_index=2,
        definition=def1,
    )

    attempt, run = _create_attempt_and_run(
        db, user_id=candidate.id, definition_id=def1.id
    )
    te_semi = _create_task_eval(
        db, attempt=attempt, task=task_semi, rubric=rubric_semi, run=run
    )
    te_zero = _create_task_eval(
        db, attempt=attempt, task=task_zero, rubric=rubric_zero, run=run
    )
    te_unlinked = _create_task_eval(
        db, attempt=attempt, task=task_unlinked, rubric=rubric_unlinked, run=run
    )

    db.add(
        CriterionEvaluation(
            task_evaluation_id=te_semi.id,
            criterion_id="auto_c",
            determination=CriterionDetermination.MET,
            rationale="MCQ passed",
            is_final=True,
        )
    )
    mr_semi = ManualReview(
        task_evaluation_id=te_semi.id,
        reviewer_id=reviewer.id,
        revision=1,
        status=ManualReviewStatus.SUBMITTED,
        submitted_at=datetime.now(UTC),
    )
    db.add(mr_semi)
    db.flush()
    db.add(
        ManualCriterionReview(
            manual_review_id=mr_semi.id,
            criterion_id="man_c",
            determination=CriterionDetermination.MET,
            reviewer_comments="ok",
        )
    )
    db.add(
        ManualReview(
            task_evaluation_id=te_zero.id,
            reviewer_id=reviewer.id,
            revision=1,
            status=ManualReviewStatus.SUBMITTED,
            submitted_at=datetime.now(UTC),
        )
    )
    db.add(
        CriterionEvaluation(
            task_evaluation_id=te_unlinked.id,
            criterion_id="u1",
            determination=CriterionDetermination.MET,
            rationale="Unlinked",
            is_final=True,
        )
    )
    db.flush()

    result = AssessmentEvidenceProjectionService(db).project_completed_run(run.id)
    db.commit()

    assert result.projected_task_count == 2
    assert result.skipped_unlinked_task_count == 1
    outcomes = {
        db.get(EvidenceItem, item_id).observed_data["task_evaluation_id"]: db.get(
            VerificationResult, vr_id
        ).outcome
        for item_id, vr_id in zip(
            result.projected_item_ids, result.verification_result_ids, strict=True
        )
    }
    assert outcomes[str(te_semi.id)] == VerificationOutcome.SUPPORTED
    assert outcomes[str(te_zero.id)] == VerificationOutcome.INCONCLUSIVE


def test_idempotent_reprojection_preserves_revoked_source_and_existing_skill_links(
    db: Session,
) -> None:
    candidate = _create_user(db)
    skill, comp = _create_skill_and_competency(db)

    # Pre-existing GitHub EvidenceSource, EvidenceItem, CandidateSkill, CandidateSkillEvidence
    gh_source = EvidenceSource(
        user_id=candidate.id,
        source_type=EvidenceSourceType.GITHUB_REPOSITORY,
        source_uri="https://github.com/example/repo",
        access_mode=AccessMode.PUBLIC,
        access_status=EvidenceSourceStatus.AVAILABLE,
    )
    db.add(gh_source)
    db.flush()
    gh_item = EvidenceItem(
        evidence_source_id=gh_source.id,
        evidence_type=EvidenceType.CODE_ARTIFACT,
        description="GitHub commit 123",
        source_locator="commit/123",
        observed_data={"sha": "123"},
    )
    db.add(gh_item)
    db.flush()
    existing_cs = CandidateSkill(user_id=candidate.id, skill_id=skill.id)
    db.add(existing_cs)
    db.flush()
    db.add(
        CandidateSkillEvidence(
            candidate_skill_id=existing_cs.id,
            evidence_item_id=gh_item.id,
        )
    )
    db.flush()

    definition, task, rubric = _create_definition_and_task(db, competency_id=comp.id)
    attempt, run = _create_attempt_and_run(
        db, user_id=candidate.id, definition_id=definition.id
    )
    te = _create_task_eval(db, attempt=attempt, task=task, rubric=rubric, run=run)
    db.add(
        CriterionEvaluation(
            task_evaluation_id=te.id,
            criterion_id="c1",
            determination=CriterionDetermination.MET,
            rationale="OK",
            is_final=True,
        )
    )
    db.flush()

    service = AssessmentEvidenceProjectionService(db)
    first = service.project_completed_run(run.id)
    db.commit()

    # Revoke assessment source out-of-band (e.g., admin revocation)
    source = db.get(EvidenceSource, first.evidence_source_id)
    assert source is not None
    source.access_status = EvidenceSourceStatus.REVOKED
    db.commit()

    # Re-projecting must be idempotent and MUST NOT reactivate REVOKED source
    second = service.project_completed_run(run.id)
    db.commit()

    assert second.projected_task_count == 0
    assert second.reused_task_count == 1
    assert second.projected_item_ids == first.projected_item_ids
    assert second.verification_result_ids == first.verification_result_ids

    db.refresh(source)
    assert source.access_status == EvidenceSourceStatus.REVOKED

    cs_links = (
        db.query(CandidateSkillEvidence)
        .filter(CandidateSkillEvidence.candidate_skill_id == existing_cs.id)
        .all()
    )
    assert len(cs_links) == 2


def test_projection_rejects_ineligible_or_corrupt_runs_and_rolls_back(
    db: Session,
) -> None:
    candidate = _create_user(db)
    _, comp = _create_skill_and_competency(db)
    definition, task, rubric = _create_definition_and_task(
        db,
        competency_id=comp.id,
        task_type=TaskType.FREE_RESPONSE,
        evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
        criteria=[{"id": "c1", "label": "C1"}],
    )
    attempt, run1 = _create_attempt_and_run(
        db,
        user_id=candidate.id,
        definition_id=definition.id,
        run_number=1,
        run_status=EvaluationRunStatus.COMPLETED,
    )
    _create_task_eval(
        db,
        attempt=attempt,
        task=task,
        rubric=rubric,
        run=run1,
        is_manual_complete=True,
    )
    db.flush()

    service = AssessmentEvidenceProjectionService(db)

    # Missing submitted ManualReview despite is_manual_complete=True
    with pytest.raises(AssessmentProjectionError):
        with db.begin_nested():
            service.project_completed_run(run1.id)

    assert (
        db.query(EvidenceSource).filter(EvidenceSource.user_id == candidate.id).count()
        == 0
    )

    # Superseded run1 when run2 exists
    run2 = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=2,
        status=EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
        evaluator_name="test-evaluator",
        evaluator_version="1.0",
        schema_version=1,
        rubric_snapshot_hash="rhash",
        submission_snapshot_hash="shash",
    )
    db.add(run2)
    db.flush()

    with pytest.raises(AssessmentProjectionError, match="superseded"):
        with db.begin_nested():
            service.project_completed_run(run1.id)
    with pytest.raises(AssessmentProjectionError, match="not COMPLETED"):
        with db.begin_nested():
            service.project_completed_run(run2.id)


def test_projection_conflict_detection_and_backfill(db: Session) -> None:
    candidate = _create_user(db)
    _, comp = _create_skill_and_competency(db)
    definition, task, rubric = _create_definition_and_task(db, competency_id=comp.id)
    attempt, run = _create_attempt_and_run(
        db, user_id=candidate.id, definition_id=definition.id
    )
    te = _create_task_eval(db, attempt=attempt, task=task, rubric=rubric, run=run)
    db.add(
        CriterionEvaluation(
            task_evaluation_id=te.id,
            criterion_id="c1",
            determination=CriterionDetermination.MET,
            rationale="OK",
            is_final=True,
        )
    )
    db.commit()

    service = AssessmentEvidenceProjectionService(db)
    results = service.backfill_completed_runs()
    db.commit()
    assert len(results) == 1
    assert results[0].projected_task_count == 1

    # Tamper with observed_data to verify conflict rejection
    item = db.get(EvidenceItem, results[0].projected_item_ids[0])
    assert item is not None
    item.observed_data = {"tampered": True}
    db.commit()

    with pytest.raises(AssessmentProjectionError, match="conflicts"):
        with db.begin_nested():
            service.project_completed_run(run.id)


def test_historical_run_preservation_reuses_attempt_source(db: Session) -> None:
    candidate = _create_user(db)
    _, comp = _create_skill_and_competency(db)
    definition, task, rubric = _create_definition_and_task(db, competency_id=comp.id)
    attempt, run1 = _create_attempt_and_run(
        db, user_id=candidate.id, definition_id=definition.id, run_number=1
    )
    te1 = _create_task_eval(db, attempt=attempt, task=task, rubric=rubric, run=run1)
    db.add(
        CriterionEvaluation(
            task_evaluation_id=te1.id,
            criterion_id="c1",
            determination=CriterionDetermination.NOT_MET,
            rationale="Run 1 failed",
            is_final=True,
        )
    )
    db.flush()

    service = AssessmentEvidenceProjectionService(db)
    res1 = service.project_completed_run(run1.id)
    db.flush()

    run2 = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=2,
        status=EvaluationRunStatus.COMPLETED,
        evaluator_name="test-evaluator",
        evaluator_version="1.0",
        schema_version=1,
        rubric_snapshot_hash="rhash",
        submission_snapshot_hash="shash",
        completed_at=datetime.now(UTC),
    )
    db.add(run2)
    db.flush()
    te2 = _create_task_eval(db, attempt=attempt, task=task, rubric=rubric, run=run2)
    db.add(
        CriterionEvaluation(
            task_evaluation_id=te2.id,
            criterion_id="c1",
            determination=CriterionDetermination.MET,
            rationale="Run 2 passed",
            is_final=True,
        )
    )
    db.flush()

    res2 = service.project_completed_run(run2.id)
    db.flush()

    assert res1.evidence_source_id == res2.evidence_source_id
    assert res1.projected_item_ids != res2.projected_item_ids
    assert res1.verification_result_ids != res2.verification_result_ids

    vr1 = db.get(VerificationResult, res1.verification_result_ids[0])
    vr2 = db.get(VerificationResult, res2.verification_result_ids[0])
    assert vr1 is not None and vr1.outcome == VerificationOutcome.CONTRADICTED
    assert vr2 is not None and vr2.outcome == VerificationOutcome.SUPPORTED
    assert (
        db.query(EvidenceItem)
        .filter(EvidenceItem.evidence_source_id == res1.evidence_source_id)
        .count()
        == 2
    )


def test_unattempted_task_projects_to_inconclusive(db: Session) -> None:
    candidate = _create_user(db)
    _, comp = _create_skill_and_competency(db)
    definition, task, rubric = _create_definition_and_task(db, competency_id=comp.id)
    attempt, run = _create_attempt_and_run(
        db, user_id=candidate.id, definition_id=definition.id
    )
    te = _create_task_eval(
        db,
        attempt=attempt,
        task=task,
        rubric=rubric,
        run=run,
        participation_status=ParticipationStatus.UNATTEMPTED,
    )
    # Even if a NOT_MET criterion row is recorded, UNATTEMPTED must project as INCONCLUSIVE
    db.add(
        CriterionEvaluation(
            task_evaluation_id=te.id,
            criterion_id="c1",
            determination=CriterionDetermination.NOT_MET,
            rationale="Unattempted",
            is_final=True,
        )
    )
    db.flush()

    result = AssessmentEvidenceProjectionService(db).project_completed_run(run.id)
    db.flush()

    vr = db.get(VerificationResult, result.verification_result_ids[0])
    assert vr is not None
    assert vr.outcome == VerificationOutcome.INCONCLUSIVE


def test_caller_transaction_rollback_leaves_no_projected_rows(db: Session) -> None:
    candidate = _create_user(db)
    skill, comp = _create_skill_and_competency(db)
    definition, task, rubric = _create_definition_and_task(db, competency_id=comp.id)
    attempt, run = _create_attempt_and_run(
        db, user_id=candidate.id, definition_id=definition.id
    )
    te = _create_task_eval(db, attempt=attempt, task=task, rubric=rubric, run=run)
    db.add(
        CriterionEvaluation(
            task_evaluation_id=te.id,
            criterion_id="c1",
            determination=CriterionDetermination.MET,
            rationale="OK",
            is_final=True,
        )
    )
    db.flush()

    with db.begin_nested() as sp:
        res = AssessmentEvidenceProjectionService(db).project_completed_run(run.id)
        db.flush()
        assert res.projected_task_count == 1
        assert db.get(EvidenceSource, res.evidence_source_id) is not None
        assert db.get(EvidenceItem, res.projected_item_ids[0]) is not None
        assert db.get(VerificationResult, res.verification_result_ids[0]) is not None
        sp.rollback()

    assert (
        db.query(EvidenceSource).filter(EvidenceSource.user_id == candidate.id).count()
        == 0
    )
    assert (
        db.query(CandidateSkill)
        .filter(
            CandidateSkill.user_id == candidate.id,
            CandidateSkill.skill_id == skill.id,
        )
        .count()
        == 0
    )
