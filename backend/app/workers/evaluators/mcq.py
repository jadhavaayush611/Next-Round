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
from app.workers.evaluator import EvaluatorFatalError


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
    # 1. Validate task choices
    raw_choices = task_payload.get("choices")
    if not isinstance(raw_choices, list) or len(raw_choices) == 0:
        raise EvaluatorFatalError(
            f"MCQ task '{task_identifier}' choices are empty or missing in task payload."
        )

    valid_choice_ids: set[str] = set()
    for choice in raw_choices:
        c_id: Any = None
        if isinstance(choice, dict):
            c_id = choice.get("id") or choice.get("label") or choice.get("text")
        elif isinstance(choice, str) and choice.strip():
            c_id = choice.strip()

        if c_id is not None and str(c_id).strip():
            c_id_clean = str(c_id).strip()
            if c_id_clean in valid_choice_ids:
                raise EvaluatorFatalError(
                    f"MCQ task '{task_identifier}' contains duplicate choice identifier: '{c_id_clean}'."
                )
            valid_choice_ids.add(c_id_clean)

    if not valid_choice_ids:
        raise EvaluatorFatalError(
            f"MCQ task '{task_identifier}' contains no valid choice identifiers."
        )

    # 2. Validate private rubric metadata solution keys
    correct_option_ids = rubric_metadata.get("correct_option_ids")
    if not isinstance(correct_option_ids, list) or len(correct_option_ids) == 0:
        raise EvaluatorFatalError(
            f"MCQ task '{task_identifier}' rubric metadata is missing 'correct_option_ids'."
        )

    seen_correct_ids: set[str] = set()
    clean_correct_ids: list[str] = []
    for opt in correct_option_ids:
        if not isinstance(opt, str) or not opt.strip():
            raise EvaluatorFatalError(
                f"MCQ task '{task_identifier}' contains non-string or empty correct option ID."
            )
        opt_clean = opt.strip()
        if opt_clean in seen_correct_ids:
            raise EvaluatorFatalError(
                f"MCQ task '{task_identifier}' rubric contains duplicate correct option ID: '{opt_clean}'."
            )
        seen_correct_ids.add(opt_clean)
        if opt_clean not in valid_choice_ids:
            raise EvaluatorFatalError(
                f"MCQ task '{task_identifier}' correct option '{opt_clean}' is not among defined task choices: "
                f"{sorted(valid_choice_ids)}."
            )
        clean_correct_ids.append(opt_clean)

    if "multi_select" in task_payload:
        multi_select = task_payload["multi_select"]
        if not isinstance(multi_select, bool):
            raise EvaluatorFatalError(
                f"MCQ task '{task_identifier}' field 'multi_select' must be a boolean, got {type(multi_select).__name__}."
            )
    else:
        multi_select = False

    if not multi_select and len(clean_correct_ids) != 1:
        raise EvaluatorFatalError(
            f"Single-choice task '{task_identifier}' rubric must specify exactly 1 correct option, "
            f"got {len(clean_correct_ids)}: {clean_correct_ids}."
        )

    if not rubric_criteria:
        raise EvaluatorFatalError(
            f"MCQ task '{task_identifier}' rubric has no evaluation criteria defined."
        )

    correct_set = set(clean_correct_ids)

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
        # Candidate attempted the task - validate payload
        raw_selected = (
            submission_payload.get("selected_option_ids")
            if isinstance(submission_payload, dict)
            else None
        )

        if not isinstance(raw_selected, list):
            determination = CriterionDetermination.NOT_MET
            rationale = (
                "Submission payload is malformed or missing 'selected_option_ids'."
            )
            observed_facts = {
                "attempted": True,
                "selected_count": 0,
                "is_conforming": False,
                "is_correct": False,
            }
        elif len(raw_selected) == 0:
            determination = CriterionDetermination.NOT_MET
            rationale = "No options were selected for this task."
            observed_facts = {
                "attempted": True,
                "selected_count": 0,
                "is_conforming": True,
                "is_correct": False,
            }
        elif not multi_select and len(raw_selected) > 1:
            determination = CriterionDetermination.NOT_MET
            rationale = f"Multiple choices ({len(raw_selected)}) selected for a single-choice task."
            observed_facts = {
                "attempted": True,
                "selected_count": len(raw_selected),
                "is_conforming": False,
                "is_correct": False,
            }
        else:
            # Validate selected options format against valid choice inventory
            selected_set: set[str] = set()
            has_duplicates = False
            has_invalid_choice = False

            for s in raw_selected:
                if not isinstance(s, str) or not s.strip():
                    has_invalid_choice = True
                    continue
                trimmed_id = s.strip()
                if trimmed_id not in valid_choice_ids:
                    has_invalid_choice = True
                elif trimmed_id in selected_set:
                    has_duplicates = True
                else:
                    selected_set.add(trimmed_id)

            if has_invalid_choice:
                determination = CriterionDetermination.NOT_MET
                rationale = "Submission contains invalid choice identifiers."
                observed_facts = {
                    "attempted": True,
                    "selected_count": len(raw_selected),
                    "is_conforming": False,
                    "is_correct": False,
                }
            elif has_duplicates:
                determination = CriterionDetermination.NOT_MET
                rationale = "Submission contains duplicate choice selections."
                observed_facts = {
                    "attempted": True,
                    "selected_count": len(raw_selected),
                    "unique_selected_count": len(selected_set),
                    "is_conforming": False,
                    "is_correct": False,
                }
            elif not multi_select:
                # Single-choice evaluation
                if selected_set == correct_set:
                    determination = CriterionDetermination.MET
                    rationale = "Selected the correct option."
                    observed_facts = {
                        "attempted": True,
                        "selected_count": 1,
                        "is_correct": True,
                    }
                else:
                    determination = CriterionDetermination.NOT_MET
                    rationale = "Selected option does not match the correct answer."
                    observed_facts = {
                        "attempted": True,
                        "selected_count": len(selected_set),
                        "is_correct": False,
                    }
            else:
                # Multi-choice evaluation
                incorrect_selections = selected_set - correct_set
                correct_selections = selected_set & correct_set

                if selected_set == correct_set:
                    determination = CriterionDetermination.MET
                    rationale = (
                        "Selected all correct options with no incorrect options."
                    )
                    observed_facts = {
                        "attempted": True,
                        "selected_count": len(selected_set),
                        "correct_count": len(correct_selections),
                        "is_all_correct": True,
                    }
                elif len(correct_selections) > 0 and len(incorrect_selections) == 0:
                    determination = CriterionDetermination.PARTIALLY_MET
                    rationale = (
                        f"Selected {len(correct_selections)} of {len(correct_set)} correct options "
                        f"with no incorrect options."
                    )
                    observed_facts = {
                        "attempted": True,
                        "selected_count": len(selected_set),
                        "correct_count": len(correct_selections),
                        "total_correct_required": len(correct_set),
                        "is_partial": True,
                    }
                else:
                    determination = CriterionDetermination.NOT_MET
                    rationale = "Selection includes incorrect options or failed to select required options."
                    observed_facts = {
                        "attempted": True,
                        "selected_count": len(selected_set),
                        "correct_count": len(correct_selections),
                        "incorrect_count": len(incorrect_selections),
                        "is_correct": False,
                    }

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
