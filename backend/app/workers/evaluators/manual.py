import uuid
from typing import Any

from app.models.assessment_task import TaskType
from app.models.evaluation import (
    CriterionEvaluation,
    ParticipationStatus,
    ReviewAssignmentStatus,
    TaskEvaluation,
)
from app.models.evaluation_rubric import EvaluationMode
from app.workers.evaluator import EvaluatorFatalError
from app.workers.evaluators.mcq import evaluate_mcq_task


def extract_automated_criterion_ids(
    rubric_criteria: list[dict[str, Any]],
    rubric_metadata: dict[str, Any],
) -> set[str]:
    """
    Extract explicitly classified automated criterion IDs using the canonical
    rubric classification rules without inferring any unmarked criteria.
    """
    automated_ids: set[str] = set()

    for item in rubric_criteria:
        if isinstance(item, dict):
            cid = item.get("criterion_id") or item.get("id")
            if isinstance(cid, str) and cid.strip():
                cid_clean = cid.strip()
                if (
                    item.get("evaluation_mode") == EvaluationMode.AUTOMATED.value
                    or item.get("is_automated") is True
                ):
                    automated_ids.add(cid_clean)

    if isinstance(rubric_metadata, dict):
        raw_auto_ids = rubric_metadata.get("automated_criterion_ids")
        if isinstance(raw_auto_ids, list):
            for raw_cid in raw_auto_ids:
                if isinstance(raw_cid, str) and raw_cid.strip():
                    automated_ids.add(raw_cid.strip())

    return automated_ids


def build_manual_task_evaluation(
    *,
    evaluation_run_id: uuid.UUID,
    attempt_id: uuid.UUID,
    task_id: uuid.UUID,
    assessment_definition_id: uuid.UUID,
    task_payload: dict[str, Any],
    rubric_criteria: list[dict[str, Any]],
    rubric_metadata: dict[str, Any],
    submission_payload: dict[str, Any],
    participation_status: ParticipationStatus,
    evaluator_version: str,
    evaluation_mode: EvaluationMode = EvaluationMode.RUBRIC_MANUAL,
    summary: str = "Awaiting manual review.",
) -> tuple[TaskEvaluation, list[CriterionEvaluation]]:
    """
    Build an unassigned TaskEvaluation shell for manual or manual-only semi-automated tasks.
    No automated evaluation is attempted and zero CriterionEvaluation rows are emitted.
    """
    task_eval = TaskEvaluation(
        evaluation_run_id=evaluation_run_id,
        attempt_id=attempt_id,
        task_id=task_id,
        assessment_definition_id=assessment_definition_id,
        participation_status=participation_status,
        evaluation_mode=evaluation_mode,
        is_automated_complete=True,
        is_manual_complete=False,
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
        summary=summary,
    )
    return task_eval, []


def evaluate_semi_automated_task(
    *,
    evaluation_run_id: uuid.UUID,
    attempt_id: uuid.UUID,
    task_id: uuid.UUID,
    task_identifier: str,
    task_type: TaskType,
    assessment_definition_id: uuid.UUID,
    task_payload: dict[str, Any],
    rubric_criteria: list[dict[str, Any]],
    rubric_metadata: dict[str, Any],
    submission_payload: dict[str, Any],
    participation_status: ParticipationStatus,
    evaluator_version: str,
) -> tuple[TaskEvaluation, list[CriterionEvaluation]]:
    """
    Evaluate a RUBRIC_SEMI_AUTOMATED task under Option A rules:
    - MULTIPLE_CHOICE with explicitly automated criteria evaluates only those criteria
      with the MCQ evaluator while preserving the full rubric snapshot and leaving
      remaining criteria for manual review.
    - Non-MCQ with zero explicitly automated criteria produces a manual-review shell.
    - Non-MCQ with one or more explicitly automated criteria fails explicitly.
    """
    automated_ids = extract_automated_criterion_ids(rubric_criteria, rubric_metadata)

    if not automated_ids:
        return build_manual_task_evaluation(
            evaluation_run_id=evaluation_run_id,
            attempt_id=attempt_id,
            task_id=task_id,
            assessment_definition_id=assessment_definition_id,
            task_payload=task_payload,
            rubric_criteria=rubric_criteria,
            rubric_metadata=rubric_metadata,
            submission_payload=submission_payload,
            participation_status=participation_status,
            evaluator_version=evaluator_version,
            evaluation_mode=EvaluationMode.RUBRIC_SEMI_AUTOMATED,
            summary="Awaiting manual review.",
        )

    if task_type != TaskType.MULTIPLE_CHOICE:
        raise EvaluatorFatalError(
            f"Task '{task_identifier}' has task type '{task_type.value}' with "
            f"'{EvaluationMode.RUBRIC_SEMI_AUTOMATED.value}' mode and explicitly classified "
            f"automated criteria {sorted(automated_ids)}, which is not supported for automated evaluation."
        )

    automated_criteria: list[dict[str, Any]] = []
    for item in rubric_criteria:
        if isinstance(item, dict):
            cid = item.get("criterion_id") or item.get("id")
            if isinstance(cid, str) and cid.strip() in automated_ids:
                automated_criteria.append(item)

    if not automated_criteria:
        raise EvaluatorFatalError(
            f"MCQ task '{task_identifier}' declares automated criterion IDs "
            f"{sorted(automated_ids)} that do not match any criterion in rubric criteria."
        )

    task_eval, crit_evals = evaluate_mcq_task(
        evaluation_run_id=evaluation_run_id,
        attempt_id=attempt_id,
        task_id=task_id,
        task_identifier=task_identifier,
        assessment_definition_id=assessment_definition_id,
        task_payload=task_payload,
        rubric_criteria=automated_criteria,
        rubric_metadata=rubric_metadata,
        submission_payload=submission_payload,
        participation_status=participation_status,
        evaluator_version=evaluator_version,
    )

    task_eval.evaluation_mode = EvaluationMode.RUBRIC_SEMI_AUTOMATED
    task_eval.is_automated_complete = True
    task_eval.is_manual_complete = False
    task_eval.assignment_status = ReviewAssignmentStatus.UNASSIGNED
    task_eval.rubric_criteria_snapshot = rubric_criteria
    task_eval.summary = "Automated criteria evaluated; awaiting manual review."
    return task_eval, crit_evals
