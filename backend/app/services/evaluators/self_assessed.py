import enum
from dataclasses import dataclass
from typing import Any

from app.schemas.learning_content import validate_safe_text
from app.services.evaluators.contracts import (
    EvaluatorConfigError,
    PracticeEvaluationOutcome,
    PracticeEvaluationResult,
    SubmissionContractError,
    ensure_strict_json_dict,
    validate_payload_size,
)

MAX_SELF_ASSESSED_SUBMISSION_BYTES = 16 * 1024  # 16 KB
MAX_REFLECTION_NOTES_BYTES = 8 * 1024  # 8 KB
PRACTICE_SELF_ASSESSED_EVALUATOR_VERSION = "practice-self-assessed-v1"


class ConfidenceLevel(enum.StrEnum):
    """Optional candidate self-reported confidence level."""

    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


@dataclass(frozen=True)
class SelfAssessedConfig:
    """Validated private evaluator configuration for a self-assessed item."""

    reference_solution_markdown: str | None
    reveal_reference_after_submit: bool


@dataclass(frozen=True)
class SelfAssessedSubmission:
    """Validated candidate self-assessed completion payload."""

    completed: bool
    confidence_level: ConfidenceLevel | None
    reflection_notes: str | None


def validate_self_assessed_candidate_payload(
    raw_payload: Any,
    *,
    item_identifier: str = "self-assessed",
) -> dict[str, Any]:
    """Validates candidate-visible self-assessed exercise payload."""
    if not isinstance(raw_payload, dict):
        raise EvaluatorConfigError(
            f"Self-assessed item '{item_identifier}' payload must be a JSON object."
        )

    instructions = raw_payload.get("instructions")
    if instructions is not None and not isinstance(instructions, str):
        raise EvaluatorConfigError(
            f"Self-assessed item '{item_identifier}' instructions must be a string."
        )

    prompts = raw_payload.get("self_check_prompts")
    if prompts is not None:
        if not isinstance(prompts, list) or not all(
            isinstance(p, str) and p.strip() for p in prompts
        ):
            raise EvaluatorConfigError(
                f"Self-assessed item '{item_identifier}' self_check_prompts must be a list of non-empty strings."
            )

    return raw_payload


def validate_self_assessed_evaluator_config(
    raw_config: Any,
    *,
    item_identifier: str = "self-assessed",
) -> SelfAssessedConfig:
    """Validates private evaluator configuration for a self-assessed item."""
    if not isinstance(raw_config, dict):
        raise EvaluatorConfigError(
            f"Self-assessed item '{item_identifier}' evaluator configuration must be a JSON object."
        )

    ref_sol = raw_config.get("reference_solution_markdown")
    cleaned_ref: str | None = None
    if ref_sol is not None:
        if not isinstance(ref_sol, str):
            raise EvaluatorConfigError(
                "reference_solution_markdown must be a string when provided."
            )
        if ref_sol.strip():
            cleaned_ref = ref_sol.strip()

    reveal_ref = raw_config.get("reveal_reference_after_submit", False)
    if not isinstance(reveal_ref, bool):
        raise EvaluatorConfigError("reveal_reference_after_submit must be a boolean.")

    return SelfAssessedConfig(
        reference_solution_markdown=cleaned_ref,
        reveal_reference_after_submit=reveal_ref,
    )


def validate_self_assessed_submission(raw_submission: Any) -> SelfAssessedSubmission:
    """
    Validates a candidate self-assessed submission.
    Requires completed=True and validates optional confidence_level and bounded reflection_notes.
    """
    payload = ensure_strict_json_dict(raw_submission, label="Self-assessed submission")
    validate_payload_size(
        payload,
        max_bytes=MAX_SELF_ASSESSED_SUBMISSION_BYTES,
        label="Self-assessed submission",
    )

    extra_keys = set(payload.keys()) - {
        "completed",
        "confidence_level",
        "reflection_notes",
    }
    if extra_keys:
        raise SubmissionContractError(
            f"Self-assessed submission contains unexpected fields: {sorted(extra_keys)}."
        )

    completed = payload.get("completed")
    if not isinstance(completed, bool) or completed is not True:
        raise SubmissionContractError(
            "Self-assessed submission requires 'completed' to be boolean true."
        )

    raw_conf = payload.get("confidence_level")
    confidence_level: ConfidenceLevel | None = None
    if raw_conf is not None:
        if not isinstance(raw_conf, str):
            raise SubmissionContractError("confidence_level must be a string.")
        try:
            confidence_level = ConfidenceLevel(raw_conf.strip().upper())
        except ValueError as exc:
            raise SubmissionContractError(
                f"Invalid confidence_level '{raw_conf}'. Allowed: LOW, MEDIUM, HIGH."
            ) from exc

    raw_notes = payload.get("reflection_notes")
    reflection_notes: str | None = None
    if raw_notes is not None:
        if not isinstance(raw_notes, str):
            raise SubmissionContractError("reflection_notes must be a string.")
        if raw_notes.strip():
            try:
                reflection_notes = validate_safe_text(
                    raw_notes,
                    field_name="reflection_notes",
                    allow_newlines=True,
                    max_utf8_bytes=MAX_REFLECTION_NOTES_BYTES,
                )
            except ValueError as exc:
                raise SubmissionContractError(str(exc)) from exc

    return SelfAssessedSubmission(
        completed=True,
        confidence_level=confidence_level,
        reflection_notes=reflection_notes,
    )


def evaluate_self_assessed_practice(
    *,
    candidate_payload: dict[str, Any],
    evaluator_config: dict[str, Any],
    submission_payload: Any,
    item_identifier: str = "self-assessed",
    evaluator_version: str = PRACTICE_SELF_ASSESSED_EVALUATOR_VERSION,
) -> PracticeEvaluationResult:
    """
    Pure evaluator for self-assessed practice exercises.
    Records completion without claiming objective verification, correctness, or proficiency.
    """
    validate_self_assessed_candidate_payload(
        candidate_payload, item_identifier=item_identifier
    )
    eval_cfg = validate_self_assessed_evaluator_config(
        evaluator_config, item_identifier=item_identifier
    )
    submission = validate_self_assessed_submission(submission_payload)

    revealed_reference = (
        eval_cfg.reference_solution_markdown
        if eval_cfg.reveal_reference_after_submit
        and eval_cfg.reference_solution_markdown is not None
        else None
    )

    return PracticeEvaluationResult(
        outcome=PracticeEvaluationOutcome.SELF_COMPLETED,
        is_objectively_evaluable=False,
        counts_toward_practice_accuracy=False,
        evaluator_version=evaluator_version,
        feedback_summary="Self-assessed completion recorded; correctness is not independently verified.",
        safe_facts={
            "completed": True,
            "is_objectively_evaluable": False,
            "confidence_level": (
                submission.confidence_level.value
                if submission.confidence_level is not None
                else None
            ),
            "has_reflection_notes": submission.reflection_notes is not None,
        },
        revealed_explanation=revealed_reference,
    )
