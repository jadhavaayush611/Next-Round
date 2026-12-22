import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.db.seed_assessments import seed_assessment_catalog
from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.assessment_definition import (
    AssessmentDefinition,
    AssessmentDifficulty,
    AssessmentStatus,
    AssessmentType,
)
from app.models.assessment_task import AssessmentTask, TaskType
from app.models.evaluation import (
    CriterionDetermination,
    CriterionEvaluation,
    EvaluationRun,
    EvaluationRunStatus,
    ParticipationStatus,
    TaskEvaluation,
)
from app.models.evaluation_rubric import EvaluationMode, EvaluationRubric
from app.models.task_submission import TaskSubmission, TaskSubmissionStatus
from app.models.user import User
from app.repositories.assessment_definition import AssessmentDefinitionRepository
from app.repositories.evaluation import (
    CriterionEvaluationRepository,
    EvaluationRunRepository,
    TaskEvaluationRepository,
)
from app.services.assessment_attempt_service import AssessmentAttemptService
from app.services.snapshot_hash import (
    compute_rubric_snapshot_hash,
    compute_submission_snapshot_hash,
)
from app.workers.evaluator import (
    ClaimedRunContext,
    EvaluatorFatalError,
    EvaluatorRegistry,
    default_evaluator_registry,
)
from app.workers.evaluators.mcq import evaluate_mcq_task
from app.workers.evaluators.standard import StandardAssessmentEvaluator
from app.workers.worker import EvaluationWorker


def _get_session_factory(db: Session) -> Callable[[], Session]:
    """Helper creating sessionmaker bound to test database engine."""
    bind = db.get_bind()
    return sessionmaker(bind=bind, autocommit=False, autoflush=False)


def _create_user(db: Session, prefix: str = "mcq_user") -> User:
    uid = uuid.uuid4().hex[:8]
    user = User(
        email=f"{prefix}_{uid}@nextround.in",
        name=f"MCQ User {uid}",
        hashed_password="hashed_pwd",
        username=f"{prefix}_{uid}",
    )
    db.add(user)
    db.flush()
    return user


def _create_mcq_definition_and_task(
    db: Session,
    *,
    multi_select: bool = False,
    correct_options: list[str] | None = None,
    choices: list[dict[str, str]] | None = None,
    rubric_mode: EvaluationMode = EvaluationMode.AUTOMATED,
) -> tuple[AssessmentDefinition, AssessmentTask, EvaluationRubric]:
    """Helper to persist a published assessment definition with an MCQ task and rubric."""
    uid = uuid.uuid4().hex[:6]
    definition = AssessmentDefinition(
        identifier=f"mcq-def-{uid}",
        version=1,
        title=f"MCQ Assessment {uid}",
        description="Assessment for MCQ evaluation testing.",
        assessment_type=AssessmentType.CONCEPTUAL_KNOWLEDGE,
        difficulty=AssessmentDifficulty.BEGINNER,
        duration_minutes=30,
        status=AssessmentStatus.PUBLISHED,
    )
    db.add(definition)
    db.flush()

    default_choices = choices or [
        {"id": "opt-a", "text": "Option A"},
        {"id": "opt-b", "text": "Option B"},
        {"id": "opt-c", "text": "Option C"},
        {"id": "opt-d", "text": "Option D"},
    ]
    task = AssessmentTask(
        assessment_definition_id=definition.id,
        identifier="task-mcq-1",
        order_index=0,
        task_type=TaskType.MULTIPLE_CHOICE,
        title="Sample MCQ Question",
        prompt="Select the correct option(s).",
        payload={
            "choices": default_choices,
            "multi_select": multi_select,
        },
        task_metadata={},
    )
    db.add(task)
    db.flush()

    default_correct = correct_options or (
        ["opt-b", "opt-c"] if multi_select else ["opt-b"]
    )
    rubric = EvaluationRubric(
        task_id=task.id,
        evaluation_mode=rubric_mode,
        criteria=[
            {
                "criterion_id": "crit-mcq-correctness",
                "name": "MCQ Correctness",
                "description": "Evaluates selection of correct answer options.",
                "eval_type": "CONFORMANCE",
                "guidelines": ["Select the correct option(s)."],
            }
        ],
        rubric_metadata={
            "correct_option_ids": default_correct,
        },
    )
    db.add(rubric)
    db.flush()

    return definition, task, rubric


# ==============================================================================
# 1. Deterministic MCQ Evaluator Unit Tests
# ==============================================================================


def test_mcq_single_select_correct_met() -> None:
    """Exact correct selection yields CriterionDetermination.MET."""
    run_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    task_id = uuid.uuid4()
    def_id = uuid.uuid4()

    task_payload = {
        "choices": [
            {"id": "opt-1", "text": "Wrong 1"},
            {"id": "opt-2", "text": "Right answer"},
            {"id": "opt-3", "text": "Wrong 2"},
        ],
        "multi_select": False,
    }
    rubric_criteria = [
        {"criterion_id": "crit-1", "name": "Accuracy", "description": "Select right"}
    ]
    rubric_metadata = {"correct_option_ids": ["opt-2"]}
    submission_payload = {"selected_option_ids": ["opt-2"]}

    task_eval, crit_evals = evaluate_mcq_task(
        evaluation_run_id=run_id,
        attempt_id=attempt_id,
        task_id=task_id,
        task_identifier="task-1",
        assessment_definition_id=def_id,
        task_payload=task_payload,
        rubric_criteria=rubric_criteria,
        rubric_metadata=rubric_metadata,
        submission_payload=submission_payload,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluator_version="v1.0.0",
    )

    assert task_eval.participation_status == ParticipationStatus.ATTEMPTED
    assert task_eval.is_automated_complete is True
    assert len(crit_evals) == 1
    assert crit_evals[0].determination == CriterionDetermination.MET
    assert crit_evals[0].observed_facts["is_correct"] is True
    assert crit_evals[0].observed_facts["selected_count"] == 1


def test_mcq_single_select_incorrect_not_met() -> None:
    """Incorrect selection yields CriterionDetermination.NOT_MET."""
    run_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    task_id = uuid.uuid4()
    def_id = uuid.uuid4()

    task_payload = {
        "choices": [
            {"id": "opt-1", "text": "Option 1"},
            {"id": "opt-2", "text": "Option 2"},
        ],
        "multi_select": False,
    }
    rubric_criteria = [{"criterion_id": "crit-1", "name": "Accuracy"}]
    rubric_metadata = {"correct_option_ids": ["opt-1"]}
    submission_payload = {"selected_option_ids": ["opt-2"]}

    task_eval, crit_evals = evaluate_mcq_task(
        evaluation_run_id=run_id,
        attempt_id=attempt_id,
        task_id=task_id,
        task_identifier="task-1",
        assessment_definition_id=def_id,
        task_payload=task_payload,
        rubric_criteria=rubric_criteria,
        rubric_metadata=rubric_metadata,
        submission_payload=submission_payload,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluator_version="v1.0.0",
    )

    assert crit_evals[0].determination == CriterionDetermination.NOT_MET
    assert crit_evals[0].observed_facts["is_correct"] is False


def test_mcq_multi_select_all_correct_met() -> None:
    """Multi-select with all correct options and no incorrect yields MET."""
    run_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    task_id = uuid.uuid4()
    def_id = uuid.uuid4()

    task_payload = {
        "choices": [
            {"id": "opt-1", "text": "Correct 1"},
            {"id": "opt-2", "text": "Correct 2"},
            {"id": "opt-3", "text": "Incorrect"},
        ],
        "multi_select": True,
    }
    rubric_criteria = [{"criterion_id": "crit-1", "name": "MultiAccuracy"}]
    rubric_metadata = {"correct_option_ids": ["opt-1", "opt-2"]}
    submission_payload = {"selected_option_ids": ["opt-1", "opt-2"]}

    task_eval, crit_evals = evaluate_mcq_task(
        evaluation_run_id=run_id,
        attempt_id=attempt_id,
        task_id=task_id,
        task_identifier="task-multi",
        assessment_definition_id=def_id,
        task_payload=task_payload,
        rubric_criteria=rubric_criteria,
        rubric_metadata=rubric_metadata,
        submission_payload=submission_payload,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluator_version="v1.0.0",
    )

    assert crit_evals[0].determination == CriterionDetermination.MET
    assert crit_evals[0].observed_facts["is_all_correct"] is True
    assert crit_evals[0].observed_facts["correct_count"] == 2


def test_mcq_multi_select_partial_credit_partially_met() -> None:
    """Multi-select with non-empty correct subset and no incorrect options yields PARTIALLY_MET."""
    run_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    task_id = uuid.uuid4()
    def_id = uuid.uuid4()

    task_payload = {
        "choices": [
            {"id": "opt-1", "text": "Correct 1"},
            {"id": "opt-2", "text": "Correct 2"},
            {"id": "opt-3", "text": "Correct 3"},
            {"id": "opt-4", "text": "Wrong"},
        ],
        "multi_select": True,
    }
    rubric_criteria = [{"criterion_id": "crit-1", "name": "MultiAccuracy"}]
    rubric_metadata = {"correct_option_ids": ["opt-1", "opt-2", "opt-3"]}
    submission_payload = {"selected_option_ids": ["opt-1", "opt-2"]}  # 2 of 3 correct

    task_eval, crit_evals = evaluate_mcq_task(
        evaluation_run_id=run_id,
        attempt_id=attempt_id,
        task_id=task_id,
        task_identifier="task-multi",
        assessment_definition_id=def_id,
        task_payload=task_payload,
        rubric_criteria=rubric_criteria,
        rubric_metadata=rubric_metadata,
        submission_payload=submission_payload,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluator_version="v1.0.0",
    )

    assert crit_evals[0].determination == CriterionDetermination.PARTIALLY_MET
    assert crit_evals[0].observed_facts["is_partial"] is True
    assert crit_evals[0].observed_facts["correct_count"] == 2
    assert crit_evals[0].observed_facts["total_correct_required"] == 3


def test_mcq_multi_select_with_incorrect_not_met() -> None:
    """Multi-select that includes any incorrect option yields NOT_MET."""
    run_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    task_id = uuid.uuid4()
    def_id = uuid.uuid4()

    task_payload = {
        "choices": [
            {"id": "opt-1", "text": "Correct 1"},
            {"id": "opt-2", "text": "Correct 2"},
            {"id": "opt-3", "text": "Incorrect"},
        ],
        "multi_select": True,
    }
    rubric_criteria = [{"criterion_id": "crit-1", "name": "MultiAccuracy"}]
    rubric_metadata = {"correct_option_ids": ["opt-1", "opt-2"]}
    submission_payload = {
        "selected_option_ids": ["opt-1", "opt-3"]
    }  # 1 correct, 1 incorrect

    task_eval, crit_evals = evaluate_mcq_task(
        evaluation_run_id=run_id,
        attempt_id=attempt_id,
        task_id=task_id,
        task_identifier="task-multi",
        assessment_definition_id=def_id,
        task_payload=task_payload,
        rubric_criteria=rubric_criteria,
        rubric_metadata=rubric_metadata,
        submission_payload=submission_payload,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluator_version="v1.0.0",
    )

    assert crit_evals[0].determination == CriterionDetermination.NOT_MET
    assert crit_evals[0].observed_facts["is_correct"] is False
    assert crit_evals[0].observed_facts["incorrect_count"] == 1


def test_mcq_unattempted_task_not_evaluated() -> None:
    """Unattempted task yields CriterionDetermination.NOT_EVALUATED."""
    run_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    task_id = uuid.uuid4()
    def_id = uuid.uuid4()

    task_payload = {
        "choices": [{"id": "opt-1", "text": "A"}, {"id": "opt-2", "text": "B"}],
        "multi_select": False,
    }
    rubric_criteria = [{"criterion_id": "crit-1", "name": "Accuracy"}]
    rubric_metadata = {"correct_option_ids": ["opt-1"]}

    task_eval, crit_evals = evaluate_mcq_task(
        evaluation_run_id=run_id,
        attempt_id=attempt_id,
        task_id=task_id,
        task_identifier="task-unattempted",
        assessment_definition_id=def_id,
        task_payload=task_payload,
        rubric_criteria=rubric_criteria,
        rubric_metadata=rubric_metadata,
        submission_payload={},
        participation_status=ParticipationStatus.UNATTEMPTED,
        evaluator_version="v1.0.0",
    )

    assert task_eval.participation_status == ParticipationStatus.UNATTEMPTED
    assert crit_evals[0].determination == CriterionDetermination.NOT_EVALUATED
    assert crit_evals[0].observed_facts["attempted"] is False


def test_mcq_invalid_choice_selection_not_met() -> None:
    """Selected options containing invalid IDs outside choice inventory yields NOT_MET."""
    run_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    task_id = uuid.uuid4()
    def_id = uuid.uuid4()

    task_payload = {
        "choices": [{"id": "opt-1", "text": "A"}],
        "multi_select": False,
    }
    rubric_criteria = [{"criterion_id": "crit-1", "name": "Accuracy"}]
    rubric_metadata = {"correct_option_ids": ["opt-1"]}
    submission_payload = {"selected_option_ids": ["opt-non-existent"]}

    task_eval, crit_evals = evaluate_mcq_task(
        evaluation_run_id=run_id,
        attempt_id=attempt_id,
        task_id=task_id,
        task_identifier="task-invalid",
        assessment_definition_id=def_id,
        task_payload=task_payload,
        rubric_criteria=rubric_criteria,
        rubric_metadata=rubric_metadata,
        submission_payload=submission_payload,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluator_version="v1.0.0",
    )

    assert crit_evals[0].determination == CriterionDetermination.NOT_MET
    assert crit_evals[0].observed_facts["is_conforming"] is False


def test_mcq_authoring_validations() -> None:
    """Authoring errors in rubric metadata or task choices raise EvaluatorFatalError."""
    run_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    task_id = uuid.uuid4()
    def_id = uuid.uuid4()

    # 1. Missing correct_option_ids
    with pytest.raises(EvaluatorFatalError, match="missing 'correct_option_ids'"):
        evaluate_mcq_task(
            evaluation_run_id=run_id,
            attempt_id=attempt_id,
            task_id=task_id,
            task_identifier="task-err",
            assessment_definition_id=def_id,
            task_payload={"choices": [{"id": "opt-1", "text": "A"}]},
            rubric_criteria=[{"criterion_id": "crit-1"}],
            rubric_metadata={},
            submission_payload={},
            participation_status=ParticipationStatus.UNATTEMPTED,
            evaluator_version="v1.0.0",
        )

    # 2. Correct option not among task choices
    with pytest.raises(EvaluatorFatalError, match="not among defined task choices"):
        evaluate_mcq_task(
            evaluation_run_id=run_id,
            attempt_id=attempt_id,
            task_id=task_id,
            task_identifier="task-err",
            assessment_definition_id=def_id,
            task_payload={"choices": [{"id": "opt-1", "text": "A"}]},
            rubric_criteria=[{"criterion_id": "crit-1"}],
            rubric_metadata={"correct_option_ids": ["opt-missing"]},
            submission_payload={},
            participation_status=ParticipationStatus.UNATTEMPTED,
            evaluator_version="v1.0.0",
        )

    # 3. Single-choice with multiple correct options
    with pytest.raises(
        EvaluatorFatalError, match="must specify exactly 1 correct option"
    ):
        evaluate_mcq_task(
            evaluation_run_id=run_id,
            attempt_id=attempt_id,
            task_id=task_id,
            task_identifier="task-err",
            assessment_definition_id=def_id,
            task_payload={
                "choices": [{"id": "opt-1", "text": "A"}, {"id": "opt-2", "text": "B"}],
                "multi_select": False,
            },
            rubric_criteria=[{"criterion_id": "crit-1"}],
            rubric_metadata={"correct_option_ids": ["opt-1", "opt-2"]},
            submission_payload={},
            participation_status=ParticipationStatus.UNATTEMPTED,
            evaluator_version="v1.0.0",
        )

    # 4. Empty choices list
    with pytest.raises(EvaluatorFatalError, match="choices are empty or missing"):
        evaluate_mcq_task(
            evaluation_run_id=run_id,
            attempt_id=attempt_id,
            task_id=task_id,
            task_identifier="task-err",
            assessment_definition_id=def_id,
            task_payload={"choices": []},
            rubric_criteria=[{"criterion_id": "crit-1"}],
            rubric_metadata={"correct_option_ids": ["opt-1"]},
            submission_payload={},
            participation_status=ParticipationStatus.UNATTEMPTED,
            evaluator_version="v1.0.0",
        )

    # 5. Empty criteria list
    with pytest.raises(EvaluatorFatalError, match="has no evaluation criteria"):
        evaluate_mcq_task(
            evaluation_run_id=run_id,
            attempt_id=attempt_id,
            task_id=task_id,
            task_identifier="task-err",
            assessment_definition_id=def_id,
            task_payload={"choices": [{"id": "opt-1", "text": "A"}]},
            rubric_criteria=[],
            rubric_metadata={"correct_option_ids": ["opt-1"]},
            submission_payload={},
            participation_status=ParticipationStatus.UNATTEMPTED,
            evaluator_version="v1.0.0",
        )


def test_mcq_zero_candidate_leakage() -> None:
    """Verifies that observed facts and rationale NEVER contain the secret correct option IDs."""
    secret_key = "super_secret_option_id_xyz"
    run_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    task_id = uuid.uuid4()
    def_id = uuid.uuid4()

    task_payload = {
        "choices": [
            {"id": "opt-1", "text": "A"},
            {"id": secret_key, "text": "Secret Answer"},
        ],
        "multi_select": False,
    }
    rubric_criteria = [{"criterion_id": "crit-1", "name": "Accuracy"}]
    rubric_metadata = {"correct_option_ids": [secret_key]}
    submission_payload = {"selected_option_ids": ["opt-1"]}  # Candidate guessed wrong

    task_eval, crit_evals = evaluate_mcq_task(
        evaluation_run_id=run_id,
        attempt_id=attempt_id,
        task_id=task_id,
        task_identifier="task-leakage-check",
        assessment_definition_id=def_id,
        task_payload=task_payload,
        rubric_criteria=rubric_criteria,
        rubric_metadata=rubric_metadata,
        submission_payload=submission_payload,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluator_version="v1.0.0",
    )

    crit = crit_evals[0]
    serialized_facts = json.dumps(crit.observed_facts)
    assert secret_key not in serialized_facts
    assert "Secret Answer" not in serialized_facts
    assert secret_key not in crit.rationale
    assert "Secret Answer" not in crit.rationale


# ==============================================================================
# 2. Standard Assessment Evaluator Tests
# ==============================================================================


def test_standard_evaluator_unsupported_task_type_fails_explicitly(db: Session) -> None:
    """StandardAssessmentEvaluator raises EvaluatorFatalError on non-MCQ task types."""
    user = _create_user(db)
    uid = uuid.uuid4().hex[:6]
    definition = AssessmentDefinition(
        identifier=f"coding-def-{uid}",
        version=1,
        title=f"Coding Assessment {uid}",
        description="Assessment with coding task.",
        assessment_type=AssessmentType.PRACTICAL_CODING,
        difficulty=AssessmentDifficulty.INTERMEDIATE,
        duration_minutes=30,
        status=AssessmentStatus.PUBLISHED,
    )
    db.add(definition)
    db.flush()

    task = AssessmentTask(
        assessment_definition_id=definition.id,
        identifier="task-coding-1",
        order_index=0,
        task_type=TaskType.CODING,
        title="Coding Task",
        prompt="Write code.",
        payload={"starter_code": "def solve(): pass"},
        task_metadata={},
    )
    db.add(task)
    db.flush()

    rubric = EvaluationRubric(
        task_id=task.id,
        evaluation_mode=EvaluationMode.AUTOMATED,
        criteria=[{"criterion_id": "crit-code", "name": "Code"}],
        rubric_metadata={},
    )
    db.add(rubric)
    db.flush()

    attempt = AssessmentAttempt(
        user_id=user.id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.SUBMITTED,
        attempt_number=1,
        started_at=datetime.now(UTC),
        submitted_at=datetime.now(UTC),
    )
    db.add(attempt)
    db.flush()
    task.rubric = rubric

    rubric_hash = compute_rubric_snapshot_hash(
        assessment_definition_id=definition.id,
        version=definition.version,
        tasks=[task],
    )
    submission_hash = compute_submission_snapshot_hash(
        attempt_id=attempt.id,
        attempt_number=attempt.attempt_number,
        submissions=[],
    )

    session_factory = _get_session_factory(db)
    evaluator = StandardAssessmentEvaluator(session_factory=session_factory)

    context = ClaimedRunContext(
        run_id=uuid.uuid4(),
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash=rubric_hash,
        submission_snapshot_hash=submission_hash,
        delivery_attempts=0,
        max_delivery_attempts=3,
        lease_token=uuid.uuid4(),
        worker_id="test-worker",
    )

    with pytest.raises(EvaluatorFatalError, match="unsupported task type 'CODING'"):
        evaluator.evaluate(context)


# ==============================================================================
# 3. Submission Queue Hook & Attempt Service Integration
# ==============================================================================


def test_submit_attempt_enqueues_evaluation_run_atomically(db: Session) -> None:
    """submit_attempt() transitions attempt to SUBMITTED and enqueues EvaluationRun in PENDING."""
    user = _create_user(db)
    definition, task, rubric = _create_mcq_definition_and_task(db)

    # Create IN_PROGRESS attempt
    attempt = AssessmentAttempt(
        user_id=user.id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.IN_PROGRESS,
        attempt_number=1,
        started_at=datetime.now(UTC),
    )
    db.add(attempt)
    db.flush()

    # Create submission
    sub = TaskSubmission(
        attempt_id=attempt.id,
        task_id=task.id,
        assessment_definition_id=definition.id,
        revision=1,
        status=TaskSubmissionStatus.COMPLETED,
        submission_payload={"selected_option_ids": ["opt-b"]},
    )
    db.add(sub)
    db.commit()

    service = AssessmentAttemptService(db)
    submitted_attempt = service.submit_attempt(attempt.id, user.id)

    assert submitted_attempt.status == AttemptStatus.SUBMITTED
    assert submitted_attempt.submitted_at is not None

    # Verify EvaluationRun was enqueued in the same transaction
    run_repo = EvaluationRunRepository(db)
    runs = list(run_repo.list_runs_for_attempt(attempt.id))
    assert len(runs) == 1

    run = runs[0]
    assert run.status == EvaluationRunStatus.PENDING
    assert run.run_number == 1
    assert run.evaluator_name == "standard_assessment_evaluator"
    assert run.evaluator_version == "v1.0.0"
    assert run.schema_version == 1
    assert len(run.rubric_snapshot_hash) == 64  # Valid SHA-256 hex string
    assert len(run.submission_snapshot_hash) == 64


def test_submit_attempt_idempotency_prevents_duplicate_runs(db: Session) -> None:
    """Repeated submit_attempt() calls do not create duplicate EvaluationRun rows."""
    user = _create_user(db)
    definition, task, rubric = _create_mcq_definition_and_task(db)

    attempt = AssessmentAttempt(
        user_id=user.id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.IN_PROGRESS,
        attempt_number=1,
        started_at=datetime.now(UTC),
    )
    db.add(attempt)
    db.flush()

    sub = TaskSubmission(
        attempt_id=attempt.id,
        task_id=task.id,
        assessment_definition_id=definition.id,
        revision=1,
        status=TaskSubmissionStatus.COMPLETED,
        submission_payload={"selected_option_ids": ["opt-b"]},
    )
    db.add(sub)
    db.commit()

    service = AssessmentAttemptService(db)

    # First submission
    att_1 = service.submit_attempt(attempt.id, user.id)
    assert att_1.status == AttemptStatus.SUBMITTED

    # Second submission (idempotent call)
    att_2 = service.submit_attempt(attempt.id, user.id)
    assert att_2.status == AttemptStatus.SUBMITTED

    run_repo = EvaluationRunRepository(db)
    runs = list(run_repo.list_runs_for_attempt(attempt.id))
    assert len(runs) == 1


# ==============================================================================
# 4. Attempt & Evaluation Run Lifecycle Consistency
# ==============================================================================


def test_attempt_status_consistency_on_worker_claim_and_completion(db: Session) -> None:
    """
    Verifies status transitions across the lifecycle:
    SUBMITTED -> EVALUATING (on claim) -> EVALUATED (on completion).
    """
    user = _create_user(db)
    definition, task, rubric = _create_mcq_definition_and_task(db)

    attempt = AssessmentAttempt(
        user_id=user.id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.IN_PROGRESS,
        attempt_number=1,
        started_at=datetime.now(UTC),
    )
    db.add(attempt)
    db.flush()

    sub = TaskSubmission(
        attempt_id=attempt.id,
        task_id=task.id,
        assessment_definition_id=definition.id,
        revision=1,
        status=TaskSubmissionStatus.COMPLETED,
        submission_payload={"selected_option_ids": ["opt-b"]},
    )
    db.add(sub)
    db.commit()

    # Step 1: Submit attempt
    service = AssessmentAttemptService(db)
    service.submit_attempt(attempt.id, user.id)

    db.refresh(attempt)
    assert attempt.status == AttemptStatus.SUBMITTED

    # Step 2: Worker claims run -> attempt transitions to EVALUATING
    session_factory = _get_session_factory(db)
    worker = EvaluationWorker(
        session_factory=session_factory,
        worker_id="test-lifecycle-worker",
        enabled=True,
    )

    context = worker._poll_and_claim()
    assert context is not None
    assert context.attempt_id == attempt.id

    db.refresh(attempt)
    assert attempt.status == AttemptStatus.EVALUATING

    # Step 3: Worker processes evaluation to completion
    worker._process_run(context)

    db.refresh(attempt)
    assert attempt.status == AttemptStatus.EVALUATED

    run_repo = EvaluationRunRepository(db)
    run = run_repo.get_by_id(context.run_id)
    assert run is not None
    assert run.status == EvaluationRunStatus.COMPLETED


def test_attempt_status_reset_to_submitted_on_run_failure(db: Session) -> None:
    """When a run terminally fails, parent AssessmentAttempt is reset from EVALUATING to SUBMITTED."""
    user = _create_user(db)
    definition, task, rubric = _create_mcq_definition_and_task(db)

    attempt = AssessmentAttempt(
        user_id=user.id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.IN_PROGRESS,
        attempt_number=1,
        started_at=datetime.now(UTC),
    )
    db.add(attempt)
    db.flush()

    # Create submission
    sub = TaskSubmission(
        attempt_id=attempt.id,
        task_id=task.id,
        assessment_definition_id=definition.id,
        revision=1,
        status=TaskSubmissionStatus.COMPLETED,
        submission_payload={"selected_option_ids": ["opt-b"]},
    )
    db.add(sub)
    db.commit()

    service = AssessmentAttemptService(db)
    service.submit_attempt(attempt.id, user.id)

    session_factory = _get_session_factory(db)

    # Use a registry that will trigger fatal error
    custom_registry = EvaluatorRegistry()
    worker = EvaluationWorker(
        session_factory=session_factory,
        registry=custom_registry,  # Missing evaluator!
        worker_id="test-fail-worker",
    )

    context = worker._poll_and_claim()
    assert context is not None

    db.refresh(attempt)
    assert attempt.status == AttemptStatus.EVALUATING

    # Process run with missing evaluator -> fails explicitly
    worker._process_run(context)

    # Run is FAILED, and attempt is safely reset to SUBMITTED (never left stranded in EVALUATING)
    db.refresh(attempt)
    assert attempt.status == AttemptStatus.SUBMITTED

    run_repo = EvaluationRunRepository(db)
    run = run_repo.get_by_id(context.run_id)
    assert run is not None
    assert run.status == EvaluationRunStatus.FAILED
    assert "Missing evaluator implementation" in (run.error_message or "")


# ==============================================================================
# 5. Stale Lease Write Rejection & Rollback Tests
# ==============================================================================


def test_persistence_rejection_on_stale_lease_token(db: Session) -> None:
    """Persisting results under an invalid lease token is rejected without modifying attempt status."""
    user = _create_user(db)
    definition, task, rubric = _create_mcq_definition_and_task(db)

    attempt = AssessmentAttempt(
        user_id=user.id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.EVALUATING,
        attempt_number=1,
        started_at=datetime.now(UTC),
        submitted_at=datetime.now(UTC),
    )
    db.add(attempt)
    db.flush()

    run_repo = EvaluationRunRepository(db)
    valid_token = uuid.uuid4()
    stale_token = uuid.uuid4()

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.RUNNING,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="hash_r",
        submission_snapshot_hash="hash_s",
        lease_token=valid_token,
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=5),
        worker_id="worker-valid",
    )
    run_repo.create_run(run)
    db.commit()

    # Attempt persistence with stale token
    task_eval = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task.id,
        assessment_definition_id=definition.id,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.AUTOMATED,
        is_automated_complete=True,
        is_manual_complete=True,
        task_payload_snapshot=task.payload,
        rubric_criteria_snapshot=rubric.criteria,
        rubric_metadata_snapshot=rubric.rubric_metadata,
        submission_payload_snapshot={},
        evaluator_version="v1.0.0",
        schema_version=1,
    )
    crit_eval = CriterionEvaluation(
        task_evaluation_id=task_eval.id,
        criterion_id="crit-mcq-correctness",
        determination=CriterionDetermination.MET,
        rationale="Faked result",
        observed_facts={},
        is_final=True,
    )

    success = run_repo.persist_evaluation_results(
        run_id=run.id,
        lease_token=stale_token,
        task_evaluations=[(task_eval, [crit_eval])],
        final_status=EvaluationRunStatus.COMPLETED,
    )
    assert success is False

    # Verify nothing persisted
    task_repo = TaskEvaluationRepository(db)
    task_evals = task_repo.list_by_run_id(run.id)
    assert len(task_evals) == 0

    # Verify attempt remains in EVALUATING
    db.refresh(attempt)
    assert attempt.status == AttemptStatus.EVALUATING


# ==============================================================================
# 4. End-to-End MCQ Evaluation with Catalog Seed Data
# ==============================================================================


def test_seed_catalog_mcq_assessment_end_to_end(db: Session) -> None:
    """
    Seeds catalog with python-memory-and-gil-mcq, creates candidate attempt,
    submits both single-select and multi-select answers, and executes EvaluationWorker.
    Verifies end-to-end evaluation correctness and scoring determinations.
    """
    # 1. Seed assessment catalog
    seed_assessment_catalog(db)

    def_repo = AssessmentDefinitionRepository(db)
    definition = def_repo.get_by_identifier_and_version("python-memory-and-gil-mcq", 1)
    assert definition is not None
    assert len(definition.tasks) == 2

    single_task = next(
        t for t in definition.tasks if t.identifier == "task-py-gil-single-choice"
    )
    multi_task = next(
        t for t in definition.tasks if t.identifier == "task-py-gc-multi-choice"
    )

    # 2. Create candidate and IN_PROGRESS attempt
    user = _create_user(db, "gil_candidate")
    attempt = AssessmentAttempt(
        user_id=user.id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.IN_PROGRESS,
        attempt_number=1,
        started_at=datetime.now(UTC),
    )
    db.add(attempt)
    db.flush()

    # 3. Create candidate submissions:
    # Single-choice: opt-2 (correct)
    sub_1 = TaskSubmission(
        attempt_id=attempt.id,
        task_id=single_task.id,
        assessment_definition_id=definition.id,
        revision=1,
        status=TaskSubmissionStatus.COMPLETED,
        submission_payload={"selected_option_ids": ["opt-2"]},
    )
    # Multi-choice: opt-gc-1 and opt-gc-3 (partial credit! 2 of 3 correct required: opt-gc-1, opt-gc-3, opt-gc-4)
    sub_2 = TaskSubmission(
        attempt_id=attempt.id,
        task_id=multi_task.id,
        assessment_definition_id=definition.id,
        revision=1,
        status=TaskSubmissionStatus.COMPLETED,
        submission_payload={"selected_option_ids": ["opt-gc-1", "opt-gc-3"]},
    )
    db.add(sub_1)
    db.add(sub_2)
    db.commit()

    # 4. Candidate submits attempt
    service = AssessmentAttemptService(db)
    submitted = service.submit_attempt(attempt.id, user.id)
    assert submitted.status == AttemptStatus.SUBMITTED

    # 5. Worker processes the run end-to-end
    session_factory = _get_session_factory(db)
    worker = EvaluationWorker(
        session_factory=session_factory,
        worker_id="end-to-end-worker",
        enabled=True,
    )
    processed = worker.poll_and_process_once()
    assert processed is True

    # 6. Verify final attempt & run status
    db.refresh(attempt)
    assert attempt.status == AttemptStatus.EVALUATED

    run_repo = EvaluationRunRepository(db)
    runs = list(run_repo.list_runs_for_attempt(attempt.id))
    assert len(runs) == 1
    eval_run = runs[0]
    assert eval_run.status == EvaluationRunStatus.COMPLETED

    # 7. Verify TaskEvaluation and CriterionEvaluation rows
    task_repo = TaskEvaluationRepository(db)
    task_evals = list(task_repo.list_by_run_id(eval_run.id))
    assert len(task_evals) == 2

    # Map by task_id
    eval_by_task = {te.task_id: te for te in task_evals}
    single_eval = eval_by_task[single_task.id]
    multi_eval = eval_by_task[multi_task.id]

    assert single_eval.is_automated_complete is True
    assert multi_eval.is_automated_complete is True

    crit_repo = CriterionEvaluationRepository(db)
    single_crits = list(crit_repo.list_by_task_evaluation_id(single_eval.id))
    multi_crits = list(crit_repo.list_by_task_evaluation_id(multi_eval.id))

    assert len(single_crits) == 1
    assert single_crits[0].determination == CriterionDetermination.MET
    assert single_crits[0].observed_facts["is_correct"] is True

    assert len(multi_crits) == 1
    assert multi_crits[0].determination == CriterionDetermination.PARTIALLY_MET
    assert multi_crits[0].observed_facts["is_partial"] is True
    assert multi_crits[0].observed_facts["correct_count"] == 2
    assert multi_crits[0].observed_facts["total_correct_required"] == 3


def test_evaluator_registry_default() -> None:
    """Verifies that StandardAssessmentEvaluator is registered in the default registry."""
    evaluator = default_evaluator_registry.get("standard_assessment_evaluator")
    assert evaluator is not None
    assert evaluator.name == "standard_assessment_evaluator"
    assert evaluator.version == "v1.0.0"


def test_mcq_attempted_empty_selection_not_met() -> None:
    """Attempted task with empty selected options evaluates to NOT_MET, not NOT_EVALUATED."""
    run_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    task_id = uuid.uuid4()
    def_id = uuid.uuid4()

    task_payload = {
        "choices": [{"id": "opt-1", "text": "A"}, {"id": "opt-2", "text": "B"}],
        "multi_select": False,
    }
    rubric_criteria = [{"criterion_id": "crit-1", "name": "Accuracy"}]
    rubric_metadata = {"correct_option_ids": ["opt-1"]}

    task_eval, crit_evals = evaluate_mcq_task(
        evaluation_run_id=run_id,
        attempt_id=attempt_id,
        task_id=task_id,
        task_identifier="task-empty-submitted",
        assessment_definition_id=def_id,
        task_payload=task_payload,
        rubric_criteria=rubric_criteria,
        rubric_metadata=rubric_metadata,
        submission_payload={"selected_option_ids": []},
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluator_version="v1.0.0",
    )

    assert task_eval.participation_status == ParticipationStatus.ATTEMPTED
    assert crit_evals[0].determination == CriterionDetermination.NOT_MET
    assert crit_evals[0].observed_facts["attempted"] is True
    assert crit_evals[0].observed_facts["selected_count"] == 0
    assert "No options were selected" in crit_evals[0].rationale


def test_mcq_attempted_malformed_payload_not_met() -> None:
    """Attempted task with non-list or missing selected_option_ids evaluates to NOT_MET, not NOT_EVALUATED."""
    run_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    task_id = uuid.uuid4()
    def_id = uuid.uuid4()

    task_payload = {
        "choices": [{"id": "opt-1", "text": "A"}],
        "multi_select": False,
    }
    rubric_criteria = [{"criterion_id": "crit-1", "name": "Accuracy"}]
    rubric_metadata = {"correct_option_ids": ["opt-1"]}

    task_eval, crit_evals = evaluate_mcq_task(
        evaluation_run_id=run_id,
        attempt_id=attempt_id,
        task_id=task_id,
        task_identifier="task-malformed",
        assessment_definition_id=def_id,
        task_payload=task_payload,
        rubric_criteria=rubric_criteria,
        rubric_metadata=rubric_metadata,
        submission_payload={"selected_option_ids": "not_a_list"},
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluator_version="v1.0.0",
    )

    assert crit_evals[0].determination == CriterionDetermination.NOT_MET
    assert crit_evals[0].observed_facts["attempted"] is True
    assert crit_evals[0].observed_facts["is_conforming"] is False
    assert "malformed" in crit_evals[0].rationale


def test_mcq_single_select_multiple_choices_not_met() -> None:
    """Single-choice task with multiple selections evaluates to NOT_MET with non-conforming facts."""
    run_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    task_id = uuid.uuid4()
    def_id = uuid.uuid4()

    task_payload = {
        "choices": [{"id": "opt-1", "text": "A"}, {"id": "opt-2", "text": "B"}],
        "multi_select": False,
    }
    rubric_criteria = [{"criterion_id": "crit-1", "name": "Accuracy"}]
    rubric_metadata = {"correct_option_ids": ["opt-1"]}

    task_eval, crit_evals = evaluate_mcq_task(
        evaluation_run_id=run_id,
        attempt_id=attempt_id,
        task_id=task_id,
        task_identifier="task-multi-on-single",
        assessment_definition_id=def_id,
        task_payload=task_payload,
        rubric_criteria=rubric_criteria,
        rubric_metadata=rubric_metadata,
        submission_payload={"selected_option_ids": ["opt-1", "opt-2"]},
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluator_version="v1.0.0",
    )

    assert crit_evals[0].determination == CriterionDetermination.NOT_MET
    assert crit_evals[0].observed_facts["attempted"] is True
    assert crit_evals[0].observed_facts["is_conforming"] is False
    assert "Multiple choices" in crit_evals[0].rationale


def test_reaper_resets_abandoned_attempt_from_evaluating_to_submitted(
    db: Session,
) -> None:
    """reap_stale_exhausted_runs resets parent attempt from EVALUATING to SUBMITTED."""
    user = _create_user(db)
    definition, task, rubric = _create_mcq_definition_and_task(db)

    attempt = AssessmentAttempt(
        user_id=user.id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.EVALUATING,
        attempt_number=1,
        started_at=datetime.now(UTC),
        submitted_at=datetime.now(UTC),
    )
    db.add(attempt)
    db.flush()

    repo = EvaluationRunRepository(db)
    expired_time = datetime.now(UTC) - timedelta(minutes=10)
    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.RUNNING,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="hash_r",
        submission_snapshot_hash="hash_s",
        lease_token=uuid.uuid4(),
        lease_expires_at=expired_time,
        delivery_attempts=3,
        max_delivery_attempts=3,
        worker_id="crashed-worker",
    )
    repo.create_run(run)
    db.commit()

    reaped_count = repo.reap_stale_exhausted_runs()
    assert reaped_count == 1

    db.refresh(attempt)
    assert attempt.status == AttemptStatus.SUBMITTED

    reaped_run = repo.get_by_id(run.id)
    assert reaped_run is not None
    assert reaped_run.status == EvaluationRunStatus.FAILED
    assert "Worker lease expired" in (reaped_run.error_message or "")


def test_stale_fail_run_cannot_reset_attempt(db: Session) -> None:
    """A stale worker calling fail_run with an expired lease token cannot reset the attempt."""
    user = _create_user(db)
    definition, task, rubric = _create_mcq_definition_and_task(db)

    attempt = AssessmentAttempt(
        user_id=user.id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.EVALUATING,
        attempt_number=1,
        started_at=datetime.now(UTC),
        submitted_at=datetime.now(UTC),
    )
    db.add(attempt)
    db.flush()

    repo = EvaluationRunRepository(db)
    token_1 = uuid.uuid4()
    token_2 = uuid.uuid4()

    # Run is currently RUNNING under token_2 (reclaimed by worker-2)
    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.RUNNING,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="hash_r",
        submission_snapshot_hash="hash_s",
        lease_token=token_2,
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=5),
        worker_id="worker-2",
    )
    repo.create_run(run)
    db.commit()

    # Stale worker-1 calls fail_run with token_1
    success = repo.fail_run(run.id, token_1, "Stale worker failed")
    assert success is False
    db.commit()

    # Verify attempt remains in EVALUATING
    db.refresh(attempt)
    assert attempt.status == AttemptStatus.EVALUATING


def test_stale_retry_run_cannot_reset_attempt(db: Session) -> None:
    """A stale worker calling retry_run with an expired lease token cannot reset the attempt."""
    user = _create_user(db)
    definition, task, rubric = _create_mcq_definition_and_task(db)

    attempt = AssessmentAttempt(
        user_id=user.id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.EVALUATING,
        attempt_number=1,
        started_at=datetime.now(UTC),
        submitted_at=datetime.now(UTC),
    )
    db.add(attempt)
    db.flush()

    repo = EvaluationRunRepository(db)
    token_1 = uuid.uuid4()
    token_2 = uuid.uuid4()

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.RUNNING,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="hash_r",
        submission_snapshot_hash="hash_s",
        lease_token=token_2,
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=5),
        worker_id="worker-2",
    )
    repo.create_run(run)
    db.commit()

    # Stale worker-1 calls retry_run with token_1
    success = repo.retry_run(
        run.id, token_1, backoff_seconds=10, error_message="Stale retry"
    )
    assert success is False
    db.commit()

    # Verify attempt remains in EVALUATING
    db.refresh(attempt)
    assert attempt.status == AttemptStatus.EVALUATING


# ==============================================================================
# 5. Targeted Hardening Tests
# ==============================================================================


def test_standard_evaluator_routes_manual_rubric_mode_to_manual_review(
    db: Session,
) -> None:
    """StandardAssessmentEvaluator routes RUBRIC_MANUAL tasks to AWAITING_MANUAL_REVIEW."""
    user = _create_user(db)
    definition, task, rubric = _create_mcq_definition_and_task(
        db, rubric_mode=EvaluationMode.RUBRIC_MANUAL
    )
    attempt = AssessmentAttempt(
        user_id=user.id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.EVALUATING,
        attempt_number=1,
        started_at=datetime.now(UTC),
        submitted_at=datetime.now(UTC),
    )
    db.add(attempt)
    db.commit()
    task.rubric = rubric

    rubric_hash = compute_rubric_snapshot_hash(
        assessment_definition_id=definition.id,
        version=definition.version,
        tasks=[task],
    )
    submission_hash = compute_submission_snapshot_hash(
        attempt_id=attempt.id,
        attempt_number=attempt.attempt_number,
        submissions=[],
    )

    evaluator = StandardAssessmentEvaluator(session_factory=_get_session_factory(db))
    context = ClaimedRunContext(
        run_id=uuid.uuid4(),
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash=rubric_hash,
        submission_snapshot_hash=submission_hash,
        delivery_attempts=1,
        max_delivery_attempts=3,
        lease_token=uuid.uuid4(),
        worker_id="test_worker",
    )

    result = evaluator.evaluate(context)
    assert result.final_status == EvaluationRunStatus.AWAITING_MANUAL_REVIEW
    assert len(result.task_evaluations) == 1
    task_eval, crit_evals = result.task_evaluations[0]  # type: ignore[misc]
    assert task_eval.evaluation_mode == EvaluationMode.RUBRIC_MANUAL
    assert task_eval.is_automated_complete is True
    assert task_eval.is_manual_complete is False
    assert crit_evals == []


def test_standard_evaluator_routes_semi_automated_rubric_mode_to_manual_review(
    db: Session,
) -> None:
    """StandardAssessmentEvaluator routes RUBRIC_SEMI_AUTOMATED tasks to AWAITING_MANUAL_REVIEW."""
    user = _create_user(db)
    definition, task, rubric = _create_mcq_definition_and_task(
        db, rubric_mode=EvaluationMode.RUBRIC_SEMI_AUTOMATED
    )
    attempt = AssessmentAttempt(
        user_id=user.id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.EVALUATING,
        attempt_number=1,
        started_at=datetime.now(UTC),
        submitted_at=datetime.now(UTC),
    )
    db.add(attempt)
    db.commit()
    task.rubric = rubric

    rubric_hash = compute_rubric_snapshot_hash(
        assessment_definition_id=definition.id,
        version=definition.version,
        tasks=[task],
    )
    submission_hash = compute_submission_snapshot_hash(
        attempt_id=attempt.id,
        attempt_number=attempt.attempt_number,
        submissions=[],
    )

    evaluator = StandardAssessmentEvaluator(session_factory=_get_session_factory(db))
    context = ClaimedRunContext(
        run_id=uuid.uuid4(),
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash=rubric_hash,
        submission_snapshot_hash=submission_hash,
        delivery_attempts=1,
        max_delivery_attempts=3,
        lease_token=uuid.uuid4(),
        worker_id="test_worker",
    )

    result = evaluator.evaluate(context)
    assert result.final_status == EvaluationRunStatus.AWAITING_MANUAL_REVIEW
    assert len(result.task_evaluations) == 1
    task_eval, crit_evals = result.task_evaluations[0]  # type: ignore[misc]
    assert task_eval.evaluation_mode == EvaluationMode.RUBRIC_SEMI_AUTOMATED
    assert task_eval.is_automated_complete is True
    assert task_eval.is_manual_complete is False
    assert crit_evals == []


def test_load_snapshots_fails_on_definition_id_mismatch(db: Session) -> None:
    """_load_snapshots raises EvaluatorFatalError if attempt.assessment_definition_id != context definition_id."""
    user = _create_user(db)
    definition, task, rubric = _create_mcq_definition_and_task(db)
    attempt = AssessmentAttempt(
        user_id=user.id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.EVALUATING,
        attempt_number=1,
        started_at=datetime.now(UTC),
        submitted_at=datetime.now(UTC),
    )
    db.add(attempt)
    db.commit()

    evaluator = StandardAssessmentEvaluator(session_factory=_get_session_factory(db))
    different_def_id = uuid.uuid4()
    context = ClaimedRunContext(
        run_id=uuid.uuid4(),
        attempt_id=attempt.id,
        assessment_definition_id=different_def_id,
        run_number=1,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="hash_r",
        submission_snapshot_hash="hash_s",
        delivery_attempts=1,
        max_delivery_attempts=3,
        lease_token=uuid.uuid4(),
        worker_id="test_worker",
    )

    with pytest.raises(
        EvaluatorFatalError, match="does not match run context definition ID"
    ):
        evaluator.evaluate(context)


def test_mcq_rejects_non_boolean_multi_select() -> None:
    """evaluate_mcq_task raises EvaluatorFatalError if multi_select is present but not a boolean."""
    run_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    task_id = uuid.uuid4()
    def_id = uuid.uuid4()

    criteria = [
        {
            "criterion_id": "crit-1",
            "name": "Crit 1",
            "guidelines": ["Select correctly."],
        }
    ]
    rubric_meta = {"correct_option_ids": ["opt-a"]}

    # Non-boolean values: string "true", integer 1, list [True], dict
    for invalid_val in ["true", 1, [True], {"val": True}]:
        task_payload = {
            "choices": [
                {"id": "opt-a", "text": "Option A"},
                {"id": "opt-b", "text": "Option B"},
            ],
            "multi_select": invalid_val,
        }
        with pytest.raises(
            EvaluatorFatalError, match="field 'multi_select' must be a boolean"
        ):
            evaluate_mcq_task(
                evaluation_run_id=run_id,
                attempt_id=attempt_id,
                task_id=task_id,
                task_identifier="task-1",
                assessment_definition_id=def_id,
                task_payload=task_payload,
                rubric_criteria=criteria,
                rubric_metadata=rubric_meta,
                submission_payload={"selected_option_ids": ["opt-a"]},
                participation_status=ParticipationStatus.ATTEMPTED,
                evaluator_version="v1.0.0",
            )


def test_mcq_rejects_duplicate_choice_identifiers() -> None:
    """evaluate_mcq_task raises EvaluatorFatalError if choices contain duplicate IDs."""
    run_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    task_id = uuid.uuid4()
    def_id = uuid.uuid4()

    criteria = [
        {
            "criterion_id": "crit-1",
            "name": "Crit 1",
            "guidelines": ["Select correctly."],
        }
    ]
    rubric_meta = {"correct_option_ids": ["opt-a"]}

    # Duplicate choice IDs in dictionary form
    task_payload_dict = {
        "choices": [
            {"id": "opt-a", "text": "Option A1"},
            {"id": "opt-a", "text": "Option A2"},
        ],
        "multi_select": False,
    }
    with pytest.raises(
        EvaluatorFatalError, match="contains duplicate choice identifier: 'opt-a'"
    ):
        evaluate_mcq_task(
            evaluation_run_id=run_id,
            attempt_id=attempt_id,
            task_id=task_id,
            task_identifier="task-dup-choices",
            assessment_definition_id=def_id,
            task_payload=task_payload_dict,
            rubric_criteria=criteria,
            rubric_metadata=rubric_meta,
            submission_payload={"selected_option_ids": ["opt-a"]},
            participation_status=ParticipationStatus.ATTEMPTED,
            evaluator_version="v1.0.0",
        )

    # Duplicate choice IDs in string form
    task_payload_str = {
        "choices": ["opt-1", "opt-2", "opt-1"],
        "multi_select": False,
    }
    with pytest.raises(
        EvaluatorFatalError, match="contains duplicate choice identifier: 'opt-1'"
    ):
        evaluate_mcq_task(
            evaluation_run_id=run_id,
            attempt_id=attempt_id,
            task_id=task_id,
            task_identifier="task-dup-str-choices",
            assessment_definition_id=def_id,
            task_payload=task_payload_str,
            rubric_criteria=criteria,
            rubric_metadata={"correct_option_ids": ["opt-1"]},
            submission_payload={"selected_option_ids": ["opt-1"]},
            participation_status=ParticipationStatus.ATTEMPTED,
            evaluator_version="v1.0.0",
        )


def test_mcq_rejects_duplicate_correct_option_ids() -> None:
    """evaluate_mcq_task raises EvaluatorFatalError if rubric specifies duplicate correct_option_ids."""
    run_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    task_id = uuid.uuid4()
    def_id = uuid.uuid4()

    task_payload = {
        "choices": [
            {"id": "opt-a", "text": "Option A"},
            {"id": "opt-b", "text": "Option B"},
            {"id": "opt-c", "text": "Option C"},
        ],
        "multi_select": True,
    }
    criteria = [
        {
            "criterion_id": "crit-1",
            "name": "Crit 1",
            "guidelines": ["Select correctly."],
        }
    ]
    rubric_meta = {"correct_option_ids": ["opt-a", "opt-b", "opt-a"]}

    with pytest.raises(
        EvaluatorFatalError, match="contains duplicate correct option ID: 'opt-a'"
    ):
        evaluate_mcq_task(
            evaluation_run_id=run_id,
            attempt_id=attempt_id,
            task_id=task_id,
            task_identifier="task-dup-correct",
            assessment_definition_id=def_id,
            task_payload=task_payload,
            rubric_criteria=criteria,
            rubric_metadata=rubric_meta,
            submission_payload={"selected_option_ids": ["opt-a", "opt-b"]},
            participation_status=ParticipationStatus.ATTEMPTED,
            evaluator_version="v1.0.0",
        )


def test_mcq_multi_select_rejects_duplicate_candidate_selections() -> None:
    """
    Candidate submitting duplicate selected_option_ids in multi-select (even with whitespace)
    is rejected as NOT_MET (non-conforming), even if unique options would otherwise produce MET.
    Verifies no answer key leakage in rationale or observed facts.
    """
    run_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    task_id = uuid.uuid4()
    def_id = uuid.uuid4()

    task_payload = {
        "choices": [
            {"id": "opt-a", "text": "Option A"},
            {"id": "opt-b", "text": "Option B"},
            {"id": "opt-c", "text": "Option C"},
        ],
        "multi_select": True,
    }
    criteria = [
        {
            "criterion_id": "crit-mcq-correctness",
            "name": "MCQ Correctness",
            "guidelines": ["Select correctly."],
        }
    ]
    rubric_meta = {"correct_option_ids": ["opt-a", "opt-b"]}

    # Case 1: Candidate submits ["opt-a", "opt-b", "  opt-a  "]
    # Without duplicate rejection, unique set {"opt-a", "opt-b"} would produce MET!
    task_eval, crit_evals = evaluate_mcq_task(
        evaluation_run_id=run_id,
        attempt_id=attempt_id,
        task_id=task_id,
        task_identifier="task-multi-dup",
        assessment_definition_id=def_id,
        task_payload=task_payload,
        rubric_criteria=criteria,
        rubric_metadata=rubric_meta,
        submission_payload={"selected_option_ids": ["opt-a", "opt-b", "  opt-a  "]},
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluator_version="v1.0.0",
    )

    assert len(crit_evals) == 1
    crit_eval = crit_evals[0]
    assert crit_eval.determination == CriterionDetermination.NOT_MET
    assert crit_eval.rationale == "Submission contains duplicate choice selections."
    assert crit_eval.observed_facts["attempted"] is True
    assert crit_eval.observed_facts["is_conforming"] is False
    assert crit_eval.observed_facts["selected_count"] == 3
    assert crit_eval.observed_facts["unique_selected_count"] == 2
    # Ensure no leakage of correct answers in rationale or observed facts
    assert "opt-a" not in crit_eval.rationale
    assert "opt-b" not in crit_eval.rationale
    assert "correct_option_ids" not in crit_eval.observed_facts

    # Case 2: Duplicate subset ["opt-a", " opt-a "] that would otherwise be PARTIALLY_MET
    task_eval2, crit_evals2 = evaluate_mcq_task(
        evaluation_run_id=run_id,
        attempt_id=attempt_id,
        task_id=task_id,
        task_identifier="task-multi-dup-partial",
        assessment_definition_id=def_id,
        task_payload=task_payload,
        rubric_criteria=criteria,
        rubric_metadata=rubric_meta,
        submission_payload={"selected_option_ids": ["opt-a", " opt-a "]},
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluator_version="v1.0.0",
    )
    assert crit_evals2[0].determination == CriterionDetermination.NOT_MET
    assert crit_evals2[0].observed_facts["is_conforming"] is False
    assert crit_evals2[0].observed_facts["selected_count"] == 2
    assert crit_evals2[0].observed_facts["unique_selected_count"] == 1
