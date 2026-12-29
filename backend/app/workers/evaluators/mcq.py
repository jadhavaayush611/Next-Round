import uuid
from typing import Any

from app.models.evaluation import (
    CriterionDetermination,
    CriterionEvaluation,
    ParticipationStatus,
    ReviewAssignmentStatus,
    TaskEvaluation,
)
from app.models.evaluation_rubric import EvaluationMode
from app.services.evaluators.contracts import (
    EvaluatorConfigError,
    PracticeEvaluationOutcome,
)
from app.services.evaluators.mcq import (
    evaluate_mcq_core,
    validate_mcq_candidate_payload,
    validate_mcq_evaluator_config,
)
from app.workers.evaluator import EvaluatorFatalError

_OUTCOME_TO_DETERMINATION: dict[PracticeEvaluationOutcome, CriterionDetermination] = {
    PracticeEvaluationOutcome.CORRECT: CriterionDetermination.MET,
    PracticeEvaluationOutcome.PARTIALLY_CORRECT: CriterionDetermination.PARTIALLY_MET,
    PracticeEvaluationOutcome.INCORRECT: CriterionDetermination.NOT_MET,
}


def evaluate_mcq_task(
    *,
    evaluation_run_id: uuid.UUID,
    attempt_id: uuid.UUID,
    task_id: uuid.UUID,
    task_identifier: str,
    assessment_definition_id: uuid.UUID,
    task_payload: dict[str, Any],
    rubric_criteria: list[dict[str, Any]],
    rubric_metadata: dict[str, Any],
    submission_payload: dict[str, Any],
    participation_status: ParticipationStatus,
    evaluator_version: str,
) -> tuple[TaskEvaluation, list[CriterionEvaluation]]:
    """
    Evaluates an individual MULTIPLE_CHOICE assessment task deterministically.

    Invariants & Security:
    - Correct option IDs are read exclusively from private rubric metadata.
    - Correct option IDs must NEVER appear in candidate-facing rationales or observed facts.
    - Rubric validation:
        - rubric_metadata must contain a non-empty list 'correct_option_ids'.
        - Every option in 'correct_option_ids' must exist in task_payload choices.
        - Single-choice tasks must specify exactly one correct option.
        - Invalid rubric metadata raises EvaluatorFatalError (authoring defect).
    - Scoring rules:
        - Single-select: exact match = MET; otherwise NOT_MET.
        - Multi-select:
            - All correct & no incorrect = MET.
            - Non-empty correct subset & no incorrect = PARTIALLY_MET.
            - Any incorrect option or empty selection = NOT_MET.
        - Unattempted task = NOT_EVALUATED.
    """
    # 1 & 2. Validate task choices and private rubric metadata solution keys
    try:
        valid_choice_ids, multi_select = validate_mcq_candidate_payload(
            task_payload, item_identifier=task_identifier
        )
        validate_mcq_evaluator_config(
            rubric_metadata,
            valid_choice_ids=valid_choice_ids,
            multi_select=multi_select,
            item_identifier=task_identifier,
        )
    except EvaluatorConfigError as exc:
        raise EvaluatorFatalError(str(exc)) from exc

    if not rubric_criteria:
        raise EvaluatorFatalError(
            f"MCQ task '{task_identifier}' rubric has no evaluation criteria defined."
        )

    # 3. Determine candidate response & outcome
    determination: CriterionDetermination
    rationale: str
    observed_facts: dict[str, Any]

    if participation_status != ParticipationStatus.ATTEMPTED:
        # Candidate did not attempt the task
        participation_status = ParticipationStatus.UNATTEMPTED
        determination = CriterionDetermination.NOT_EVALUATED
        rationale = "Task was not attempted by the candidate."
        observed_facts = {
            "attempted": False,
            "selected_count": 0,
            "is_conforming": False,
        }
    else:
        try:
            core_outcome = evaluate_mcq_core(
                task_payload=task_payload,
                evaluator_config=rubric_metadata,
                submission_payload=submission_payload,
                item_identifier=task_identifier,
            )
        except EvaluatorConfigError as exc:
            raise EvaluatorFatalError(str(exc)) from exc

        determination = _OUTCOME_TO_DETERMINATION[core_outcome.outcome]
        rationale = core_outcome.rationale
        observed_facts = core_outcome.observed_facts

    # 4. Generate TaskEvaluation and CriterionEvaluation rows
    task_eval = TaskEvaluation(
        evaluation_run_id=evaluation_run_id,
        attempt_id=attempt_id,
        task_id=task_id,
        assessment_definition_id=assessment_definition_id,
        participation_status=participation_status,
        evaluation_mode=EvaluationMode.AUTOMATED,
        is_automated_complete=True,
        is_manual_complete=True,
        task_payload_snapshot=task_payload,
        rubric_criteria_snapshot=rubric_criteria,
        rubric_metadata_snapshot=rubric_metadata,
        submission_payload_snapshot=(
            submission_payload
            if participation_status == ParticipationStatus.ATTEMPTED
            else {}
        ),
        evaluator_version=evaluator_version,
        schema_version=1,
        assignment_status=ReviewAssignmentStatus.UNASSIGNED,
        summary=f"Automated evaluation completed with determination: {determination.value}.",
    )

    criterion_evals: list[CriterionEvaluation] = []
    for criterion in rubric_criteria:
        c_id = criterion.get("criterion_id") or criterion.get("id")
        if not c_id or not isinstance(c_id, str) or not c_id.strip():
            raise EvaluatorFatalError(
                f"MCQ task '{task_identifier}' rubric contains a criterion with empty or invalid identifier: {criterion}"
            )
        crit_eval = CriterionEvaluation(
            task_evaluation_id=task_eval.id,
            criterion_id=c_id.strip(),
            determination=determination,
            rationale=rationale,
            observed_facts=observed_facts,
            is_final=True,
        )
        criterion_evals.append(crit_eval)

    return task_eval, criterion_evals
