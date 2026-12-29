import enum
from dataclasses import dataclass
from typing import Any

from app.schemas.task_submission import calculate_payload_bytes, canonical_json_dumps


class PracticeEvaluationOutcome(enum.StrEnum):
    """Deterministic outcome classification for practice item evaluations."""

    CORRECT = "CORRECT"
    PARTIALLY_CORRECT = "PARTIALLY_CORRECT"
    INCORRECT = "INCORRECT"
    SELF_COMPLETED = "SELF_COMPLETED"


class EvaluatorKernelError(ValueError):
    """Base error for stateless evaluator kernel validation and execution."""


class EvaluatorConfigError(EvaluatorKernelError):
    """Raised when private evaluator configuration or item payload is invalid."""


class SubmissionContractError(EvaluatorKernelError):
    """Raised when a candidate submission payload violates the item contract."""


@dataclass(frozen=True)
class PracticeEvaluationResult:
    """
    Typed, deterministic evaluation result returned by practice evaluator kernels.
    Contains only candidate-safe outcome facts and optional post-submission explanation.
    """

    outcome: PracticeEvaluationOutcome
    is_objectively_evaluable: bool
    counts_toward_practice_accuracy: bool
    evaluator_version: str
    feedback_summary: str
    safe_facts: dict[str, Any]
    revealed_explanation: str | None = None


def ensure_strict_json_dict(raw: Any, *, label: str) -> dict[str, Any]:
    """
    Validates that a payload is a dictionary and strictly JSON-serializable
    (rejecting NaN, Infinity, -Infinity, and non-JSON types).
    """
    if not isinstance(raw, dict):
        raise SubmissionContractError(f"{label} must be a JSON object (dictionary).")
    try:
        canonical_json_dumps(raw)
    except (TypeError, ValueError) as exc:
        raise SubmissionContractError(
            f"{label} is not strictly JSON compliant: {exc}"
        ) from exc
    return raw


def validate_payload_size(
    payload: dict[str, Any], *, max_bytes: int, label: str
) -> int:
    """Validates canonical UTF-8 byte size of a JSON dictionary payload."""
    byte_size = calculate_payload_bytes(payload)
    if byte_size > max_bytes:
        raise SubmissionContractError(
            f"{label} size ({byte_size} bytes) exceeds maximum allowed ({max_bytes} bytes)."
        )
    return byte_size


def project_candidate_feedback(result: PracticeEvaluationResult) -> dict[str, Any]:
    """
    Projects a PracticeEvaluationResult into an explicitly allowlisted
    candidate-safe dictionary.
    """
    projected: dict[str, Any] = {
        "outcome": result.outcome.value,
        "is_objectively_evaluable": result.is_objectively_evaluable,
        "counts_toward_practice_accuracy": result.counts_toward_practice_accuracy,
        "evaluator_version": result.evaluator_version,
        "feedback_summary": result.feedback_summary,
        "safe_facts": dict(result.safe_facts),
    }
    if result.revealed_explanation is not None:
        projected["revealed_explanation"] = result.revealed_explanation
    return projected
