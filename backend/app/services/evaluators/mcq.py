from dataclasses import dataclass
from typing import Any

from app.services.evaluators.contracts import (
    EvaluatorConfigError,
    PracticeEvaluationOutcome,
    PracticeEvaluationResult,
    SubmissionContractError,
    ensure_strict_json_dict,
    validate_payload_size,
)

MAX_MCQ_SUBMISSION_BYTES = 16 * 1024  # 16 KB
PRACTICE_MCQ_EVALUATOR_VERSION = "practice-mcq-v1"


@dataclass(frozen=True)
class McqCoreOutcome:
    """
    Pure, persistence-free MCQ grading outcome.
    Shared by both formal assessment evaluation and practice evaluation.
    """

    outcome: PracticeEvaluationOutcome
    rationale: str
    observed_facts: dict[str, Any]


def validate_mcq_candidate_payload(
    raw_payload: Any,
    *,
    item_identifier: str = "mcq",
) -> tuple[frozenset[str], bool]:
    """
    Validates candidate-visible MCQ payload and extracts (valid_choice_ids, multi_select).
    Raises EvaluatorConfigError on invalid choice or multi_select configuration.
    """
    if not isinstance(raw_payload, dict):
        raise EvaluatorConfigError(
            f"MCQ task '{item_identifier}' payload must be a JSON object."
        )

    raw_choices = raw_payload.get("choices")
    if not isinstance(raw_choices, list) or len(raw_choices) == 0:
        raise EvaluatorConfigError(
            f"MCQ task '{item_identifier}' choices are empty or missing in task payload."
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
                raise EvaluatorConfigError(
                    f"MCQ task '{item_identifier}' contains duplicate choice identifier: '{c_id_clean}'."
                )
            valid_choice_ids.add(c_id_clean)

    if not valid_choice_ids:
        raise EvaluatorConfigError(
            f"MCQ task '{item_identifier}' contains no valid choice identifiers."
        )

    if "multi_select" in raw_payload:
        multi_select = raw_payload["multi_select"]
        if not isinstance(multi_select, bool):
            raise EvaluatorConfigError(
                f"MCQ task '{item_identifier}' field 'multi_select' must be a boolean, "
                f"got {type(multi_select).__name__}."
            )
    else:
        multi_select = False

    return frozenset(valid_choice_ids), multi_select


def validate_mcq_evaluator_config(
    raw_config: Any,
    *,
    valid_choice_ids: frozenset[str],
    multi_select: bool,
    item_identifier: str = "mcq",
) -> tuple[str, ...]:
    """
    Validates private MCQ evaluator configuration against candidate-visible choices.
    Returns a deduplicated tuple of valid correct_option_ids.
    """
    if not isinstance(raw_config, dict):
        raise EvaluatorConfigError(
            f"MCQ task '{item_identifier}' evaluator configuration must be a JSON object."
        )

    correct_option_ids = raw_config.get("correct_option_ids")
    if not isinstance(correct_option_ids, list) or len(correct_option_ids) == 0:
        raise EvaluatorConfigError(
            f"MCQ task '{item_identifier}' rubric metadata is missing 'correct_option_ids'."
        )

    seen_correct_ids: set[str] = set()
    clean_correct_ids: list[str] = []
    for opt in correct_option_ids:
        if not isinstance(opt, str) or not opt.strip():
            raise EvaluatorConfigError(
                f"MCQ task '{item_identifier}' contains non-string or empty correct option ID."
            )
        opt_clean = opt.strip()
        if opt_clean in seen_correct_ids:
            raise EvaluatorConfigError(
                f"MCQ task '{item_identifier}' rubric contains duplicate correct option ID: '{opt_clean}'."
            )
        seen_correct_ids.add(opt_clean)
        if opt_clean not in valid_choice_ids:
            raise EvaluatorConfigError(
                f"MCQ task '{item_identifier}' correct option '{opt_clean}' is not among defined task choices: "
                f"{sorted(valid_choice_ids)}."
            )
        clean_correct_ids.append(opt_clean)

    if not multi_select and len(clean_correct_ids) != 1:
        raise EvaluatorConfigError(
            f"Single-choice task '{item_identifier}' rubric must specify exactly 1 correct option, "
            f"got {len(clean_correct_ids)}: {clean_correct_ids}."
        )

    if "reveal_explanation_on_submit" in raw_config and not isinstance(
        raw_config["reveal_explanation_on_submit"], bool
    ):
        raise EvaluatorConfigError(
            f"MCQ task '{item_identifier}' field 'reveal_explanation_on_submit' must be a boolean."
        )

    return tuple(clean_correct_ids)


def validate_mcq_submission(
    raw_submission: Any,
    *,
    valid_choice_ids: frozenset[str],
    multi_select: bool,
) -> list[str]:
    """
    Strictly validates a candidate MCQ submission payload for practice.
    Rejects non-JSON/non-finite payloads, unknown keys, non-list selections,
    empty/invalid choice IDs, duplicates, and multi-selections on single-select items.
    """
    payload = ensure_strict_json_dict(raw_submission, label="MCQ submission")
    validate_payload_size(
        payload, max_bytes=MAX_MCQ_SUBMISSION_BYTES, label="MCQ submission"
    )

    extra_keys = set(payload.keys()) - {"selected_option_ids"}
    if extra_keys:
        raise SubmissionContractError(
            f"MCQ submission contains unexpected fields: {sorted(extra_keys)}."
        )

    raw_selected = payload.get("selected_option_ids")
    if not isinstance(raw_selected, list):
        raise SubmissionContractError(
            "MCQ submission must include 'selected_option_ids' as a list."
        )

    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_selected:
        if not isinstance(item, str) or not item.strip():
            raise SubmissionContractError("MCQ option ID must be a non-empty string.")
        opt_id = item.strip()
        if opt_id not in valid_choice_ids:
            raise SubmissionContractError(
                f"Invalid MCQ option ID '{opt_id}'. Allowed choices: {sorted(valid_choice_ids)}."
            )
        if opt_id in seen:
            raise SubmissionContractError(
                f"Duplicate MCQ option selection '{opt_id}' is not allowed."
            )
        seen.add(opt_id)
        cleaned.append(opt_id)

    if not multi_select and len(cleaned) > 1:
        raise SubmissionContractError(
            f"Single-choice MCQ allows at most 1 selection; {len(cleaned)} were submitted."
        )

    return cleaned


def evaluate_mcq_core(
    *,
    task_payload: dict[str, Any],
    evaluator_config: dict[str, Any],
    submission_payload: Any,
    item_identifier: str = "mcq",
) -> McqCoreOutcome:
    """
    Pure, stateless MCQ grading kernel.
    Validates task choices and private answer key, then grades submission_payload
    without ever exposing correct_option_ids in rationale or observed_facts.
    """
    valid_choice_ids, multi_select = validate_mcq_candidate_payload(
        task_payload, item_identifier=item_identifier
    )
    clean_correct_ids = validate_mcq_evaluator_config(
        evaluator_config,
        valid_choice_ids=valid_choice_ids,
        multi_select=multi_select,
        item_identifier=item_identifier,
    )
    correct_set = set(clean_correct_ids)

    raw_selected = (
        submission_payload.get("selected_option_ids")
        if isinstance(submission_payload, dict)
        else None
    )

    if not isinstance(raw_selected, list):
        return McqCoreOutcome(
            outcome=PracticeEvaluationOutcome.INCORRECT,
            rationale="Submission payload is malformed or missing 'selected_option_ids'.",
            observed_facts={
                "attempted": True,
                "selected_count": 0,
                "is_conforming": False,
                "is_correct": False,
            },
        )

    if len(raw_selected) == 0:
        return McqCoreOutcome(
            outcome=PracticeEvaluationOutcome.INCORRECT,
            rationale="No options were selected for this task.",
            observed_facts={
                "attempted": True,
                "selected_count": 0,
                "is_conforming": True,
                "is_correct": False,
            },
        )

    if not multi_select and len(raw_selected) > 1:
        return McqCoreOutcome(
            outcome=PracticeEvaluationOutcome.INCORRECT,
            rationale=f"Multiple choices ({len(raw_selected)}) selected for a single-choice task.",
            observed_facts={
                "attempted": True,
                "selected_count": len(raw_selected),
                "is_conforming": False,
                "is_correct": False,
            },
        )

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
        return McqCoreOutcome(
            outcome=PracticeEvaluationOutcome.INCORRECT,
            rationale="Submission contains invalid choice identifiers.",
            observed_facts={
                "attempted": True,
                "selected_count": len(raw_selected),
                "is_conforming": False,
                "is_correct": False,
            },
        )

    if has_duplicates:
        return McqCoreOutcome(
            outcome=PracticeEvaluationOutcome.INCORRECT,
            rationale="Submission contains duplicate choice selections.",
            observed_facts={
                "attempted": True,
                "selected_count": len(raw_selected),
                "unique_selected_count": len(selected_set),
                "is_conforming": False,
                "is_correct": False,
            },
        )

    if not multi_select:
        if selected_set == correct_set:
            return McqCoreOutcome(
                outcome=PracticeEvaluationOutcome.CORRECT,
                rationale="Selected the correct option.",
                observed_facts={
                    "attempted": True,
                    "selected_count": 1,
                    "is_correct": True,
                },
            )
        return McqCoreOutcome(
            outcome=PracticeEvaluationOutcome.INCORRECT,
            rationale="Selected option does not match the correct answer.",
            observed_facts={
                "attempted": True,
                "selected_count": len(selected_set),
                "is_correct": False,
            },
        )

    incorrect_selections = selected_set - correct_set
    correct_selections = selected_set & correct_set

    if selected_set == correct_set:
        return McqCoreOutcome(
            outcome=PracticeEvaluationOutcome.CORRECT,
            rationale="Selected all correct options with no incorrect options.",
            observed_facts={
                "attempted": True,
                "selected_count": len(selected_set),
                "correct_count": len(correct_selections),
                "is_all_correct": True,
            },
        )

    if len(correct_selections) > 0 and len(incorrect_selections) == 0:
        return McqCoreOutcome(
            outcome=PracticeEvaluationOutcome.PARTIALLY_CORRECT,
            rationale=(
                f"Selected {len(correct_selections)} of {len(correct_set)} correct options "
                f"with no incorrect options."
            ),
            observed_facts={
                "attempted": True,
                "selected_count": len(selected_set),
                "correct_count": len(correct_selections),
                "total_correct_required": len(correct_set),
                "is_partial": True,
            },
        )

    return McqCoreOutcome(
        outcome=PracticeEvaluationOutcome.INCORRECT,
        rationale="Selection includes incorrect options or failed to select required options.",
        observed_facts={
            "attempted": True,
            "selected_count": len(selected_set),
            "correct_count": len(correct_selections),
            "incorrect_count": len(incorrect_selections),
            "is_correct": False,
        },
    )


def evaluate_mcq_practice(
    *,
    candidate_payload: dict[str, Any],
    evaluator_config: dict[str, Any],
    submission_payload: Any,
    explanation_markdown: str | None = None,
    item_identifier: str = "mcq",
    evaluator_version: str = PRACTICE_MCQ_EVALUATOR_VERSION,
) -> PracticeEvaluationResult:
    """
    Validates MCQ config and candidate submission, then returns a typed,
    candidate-safe PracticeEvaluationResult.
    """
    valid_choice_ids, multi_select = validate_mcq_candidate_payload(
        candidate_payload, item_identifier=item_identifier
    )
    validate_mcq_evaluator_config(
        evaluator_config,
        valid_choice_ids=valid_choice_ids,
        multi_select=multi_select,
        item_identifier=item_identifier,
    )
    cleaned_selected = validate_mcq_submission(
        submission_payload,
        valid_choice_ids=valid_choice_ids,
        multi_select=multi_select,
    )

    core = evaluate_mcq_core(
        task_payload=candidate_payload,
        evaluator_config=evaluator_config,
        submission_payload={"selected_option_ids": cleaned_selected},
        item_identifier=item_identifier,
    )

    reveal_explanation = bool(
        evaluator_config.get("reveal_explanation_on_submit", False)
    )
    revealed_text = (
        explanation_markdown.strip()
        if reveal_explanation
        and isinstance(explanation_markdown, str)
        and explanation_markdown.strip()
        else None
    )

    return PracticeEvaluationResult(
        outcome=core.outcome,
        is_objectively_evaluable=True,
        counts_toward_practice_accuracy=True,
        evaluator_version=evaluator_version,
        feedback_summary=core.rationale,
        safe_facts=core.observed_facts,
        revealed_explanation=revealed_text,
    )
