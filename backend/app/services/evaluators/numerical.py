import math
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from app.services.evaluators.contracts import (
    EvaluatorConfigError,
    PracticeEvaluationOutcome,
    PracticeEvaluationResult,
    SubmissionContractError,
    ensure_strict_json_dict,
    validate_payload_size,
)

MAX_NUMERICAL_SUBMISSION_BYTES = 4 * 1024  # 4 KB
PRACTICE_NUMERICAL_EVALUATOR_VERSION = "practice-numerical-v1"


@dataclass(frozen=True)
class NumericalCandidateConfig:
    """Validated candidate-visible numerical item configuration."""

    unit: str | None
    expected_precision: int | None


@dataclass(frozen=True)
class NumericalConfig:
    """Validated private evaluator configuration for a numerical practice item."""

    expected_value: Decimal
    tolerance_abs: Decimal | None
    tolerance_rel: Decimal | None
    unit: str | None
    reveal_explanation_on_submit: bool


@dataclass(frozen=True)
class NumericalSubmission:
    """Validated candidate numerical submission."""

    value: Decimal
    unit: str | None


def parse_finite_decimal(
    value: Any,
    *,
    field_name: str,
    as_submission: bool = False,
) -> Decimal:
    """
    Parses int, float, str, or Decimal into a finite Decimal.
    Rejects booleans, NaN, Infinity, -Infinity, sNaN, and malformed inputs.
    """
    err_cls = SubmissionContractError if as_submission else EvaluatorConfigError

    if isinstance(value, bool) or value is None:
        raise err_cls(f"{field_name} must be a finite decimal number.")

    parsed: Decimal
    if isinstance(value, Decimal):
        parsed = value
    elif isinstance(value, int):
        parsed = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise err_cls(f"{field_name} must be finite (NaN/Infinity not allowed).")
        parsed = Decimal(str(value))
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise err_cls(f"{field_name} cannot be empty.")
        try:
            parsed = Decimal(stripped)
        except InvalidOperation as exc:
            raise err_cls(
                f"{field_name} is not a valid decimal number: '{value}'."
            ) from exc
    else:
        raise err_cls(
            f"{field_name} must be a number or numeric string, got {type(value).__name__}."
        )

    if not parsed.is_finite():
        raise err_cls(f"{field_name} must be finite (NaN/Infinity not allowed).")

    return parsed


def _normalize_optional_unit(
    raw_unit: Any, *, field_name: str, as_submission: bool = False
) -> str | None:
    err_cls = SubmissionContractError if as_submission else EvaluatorConfigError
    if raw_unit is None:
        return None
    if not isinstance(raw_unit, str):
        raise err_cls(f"{field_name} must be a string when provided.")
    cleaned = raw_unit.strip()
    if not cleaned:
        return None
    if len(cleaned) > 50:
        raise err_cls(f"{field_name} exceeds maximum length of 50 characters.")
    return cleaned


def validate_numerical_candidate_payload(
    raw_payload: Any,
    *,
    item_identifier: str = "numerical",
) -> NumericalCandidateConfig:
    """Validates candidate-visible numerical item metadata."""
    if not isinstance(raw_payload, dict):
        raise EvaluatorConfigError(
            f"Numerical item '{item_identifier}' payload must be a JSON object."
        )

    unit = _normalize_optional_unit(
        raw_payload.get("unit"), field_name="unit", as_submission=False
    )

    raw_precision = raw_payload.get("expected_precision")
    expected_precision: int | None = None
    if raw_precision is not None:
        if isinstance(raw_precision, bool) or not isinstance(raw_precision, int):
            raise EvaluatorConfigError(
                f"Numerical item '{item_identifier}' expected_precision must be an integer."
            )
        if raw_precision < 0 or raw_precision > 12:
            raise EvaluatorConfigError(
                f"Numerical item '{item_identifier}' expected_precision must be between 0 and 12."
            )
        expected_precision = raw_precision

    return NumericalCandidateConfig(unit=unit, expected_precision=expected_precision)


def validate_numerical_evaluator_config(
    raw_config: Any,
    *,
    candidate_unit: str | None = None,
    item_identifier: str = "numerical",
) -> NumericalConfig:
    """Validates private numerical evaluator configuration."""
    if not isinstance(raw_config, dict):
        raise EvaluatorConfigError(
            f"Numerical item '{item_identifier}' evaluator configuration must be a JSON object."
        )

    if "expected_value" not in raw_config:
        raise EvaluatorConfigError(
            f"Numerical item '{item_identifier}' evaluator configuration is missing 'expected_value'."
        )

    expected_value = parse_finite_decimal(
        raw_config["expected_value"], field_name="expected_value", as_submission=False
    )

    tolerance_abs: Decimal | None = None
    if raw_config.get("tolerance_abs") is not None:
        tolerance_abs = parse_finite_decimal(
            raw_config["tolerance_abs"], field_name="tolerance_abs", as_submission=False
        )
        if tolerance_abs < Decimal("0"):
            raise EvaluatorConfigError("tolerance_abs must be non-negative.")

    tolerance_rel: Decimal | None = None
    if raw_config.get("tolerance_rel") is not None:
        tolerance_rel = parse_finite_decimal(
            raw_config["tolerance_rel"], field_name="tolerance_rel", as_submission=False
        )
        if tolerance_rel < Decimal("0"):
            raise EvaluatorConfigError("tolerance_rel must be non-negative.")

    config_unit = _normalize_optional_unit(
        raw_config.get("unit"), field_name="unit", as_submission=False
    )
    if (
        candidate_unit is not None
        and config_unit is not None
        and candidate_unit.lower() != config_unit.lower()
    ):
        raise EvaluatorConfigError(
            f"Numerical item '{item_identifier}' candidate unit '{candidate_unit}' "
            f"conflicts with evaluator unit '{config_unit}'."
        )

    effective_unit = config_unit if config_unit is not None else candidate_unit

    reveal_explanation = raw_config.get("reveal_explanation_on_submit", False)
    if not isinstance(reveal_explanation, bool):
        raise EvaluatorConfigError("reveal_explanation_on_submit must be a boolean.")

    return NumericalConfig(
        expected_value=expected_value,
        tolerance_abs=tolerance_abs,
        tolerance_rel=tolerance_rel,
        unit=effective_unit,
        reveal_explanation_on_submit=reveal_explanation,
    )


def validate_numerical_submission(
    raw_submission: Any,
    *,
    expected_unit: str | None = None,
) -> NumericalSubmission:
    """
    Validates a candidate numerical submission.
    Enforces strict JSON, finite Decimal value, and explicit unit compatibility
    without implicit unit conversion.
    """
    payload = ensure_strict_json_dict(raw_submission, label="Numerical submission")
    validate_payload_size(
        payload, max_bytes=MAX_NUMERICAL_SUBMISSION_BYTES, label="Numerical submission"
    )

    extra_keys = set(payload.keys()) - {"value", "unit"}
    if extra_keys:
        raise SubmissionContractError(
            f"Numerical submission contains unexpected fields: {sorted(extra_keys)}."
        )

    if "value" not in payload:
        raise SubmissionContractError("Numerical submission must include 'value'.")

    value = parse_finite_decimal(
        payload["value"], field_name="value", as_submission=True
    )
    submitted_unit = _normalize_optional_unit(
        payload.get("unit"), field_name="unit", as_submission=True
    )

    if expected_unit is not None:
        if submitted_unit is None:
            raise SubmissionContractError(
                f"Unit '{expected_unit}' is required for this numerical item."
            )
        if submitted_unit.lower() != expected_unit.lower():
            raise SubmissionContractError(
                f"Unit mismatch: expected '{expected_unit}', got '{submitted_unit}'. "
                "Unit conversion is not supported."
            )
    elif submitted_unit is not None:
        raise SubmissionContractError(
            f"Unexpected unit '{submitted_unit}' provided for unitless numerical item."
        )

    return NumericalSubmission(value=value, unit=submitted_unit)


def evaluate_numerical_practice(
    *,
    candidate_payload: dict[str, Any],
    evaluator_config: dict[str, Any],
    submission_payload: Any,
    explanation_markdown: str | None = None,
    item_identifier: str = "numerical",
    evaluator_version: str = PRACTICE_NUMERICAL_EVALUATOR_VERSION,
) -> PracticeEvaluationResult:
    """
    Pure Decimal-based numerical evaluator for practice items.
    Never exposes expected_value, tolerance_abs, or tolerance_rel in safe_facts
    or feedback_summary.
    """
    cand_cfg = validate_numerical_candidate_payload(
        candidate_payload, item_identifier=item_identifier
    )
    eval_cfg = validate_numerical_evaluator_config(
        evaluator_config,
        candidate_unit=cand_cfg.unit,
        item_identifier=item_identifier,
    )
    submission = validate_numerical_submission(
        submission_payload, expected_unit=eval_cfg.unit
    )

    diff = abs(submission.value - eval_cfg.expected_value)
    has_abs = eval_cfg.tolerance_abs is not None
    has_rel = eval_cfg.tolerance_rel is not None

    if has_abs and has_rel:
        assert eval_cfg.tolerance_abs is not None
        assert eval_cfg.tolerance_rel is not None
        effective_tol = max(
            eval_cfg.tolerance_abs,
            eval_cfg.tolerance_rel * abs(eval_cfg.expected_value),
        )
        is_correct = diff <= effective_tol
        mode = "tolerance"
    elif has_abs:
        assert eval_cfg.tolerance_abs is not None
        is_correct = diff <= eval_cfg.tolerance_abs
        mode = "tolerance"
    elif has_rel:
        assert eval_cfg.tolerance_rel is not None
        effective_tol = eval_cfg.tolerance_rel * abs(eval_cfg.expected_value)
        is_correct = diff <= effective_tol
        mode = "tolerance"
    else:
        is_correct = submission.value == eval_cfg.expected_value
        mode = "exact"

    outcome = (
        PracticeEvaluationOutcome.CORRECT
        if is_correct
        else PracticeEvaluationOutcome.INCORRECT
    )
    if is_correct:
        feedback_summary = (
            "Submitted numerical value matches the expected answer."
            if mode == "exact"
            else "Submitted numerical value is within the configured tolerance."
        )
    else:
        feedback_summary = (
            "Submitted numerical value does not match the expected answer."
            if mode == "exact"
            else "Submitted numerical value is outside the configured tolerance."
        )

    revealed_text = (
        explanation_markdown.strip()
        if eval_cfg.reveal_explanation_on_submit
        and isinstance(explanation_markdown, str)
        and explanation_markdown.strip()
        else None
    )

    return PracticeEvaluationResult(
        outcome=outcome,
        is_objectively_evaluable=True,
        counts_toward_practice_accuracy=True,
        evaluator_version=evaluator_version,
        feedback_summary=feedback_summary,
        safe_facts={
            "attempted": True,
            "is_correct": is_correct,
            "evaluation_mode": mode,
            "unit": eval_cfg.unit,
        },
        revealed_explanation=revealed_text,
    )
