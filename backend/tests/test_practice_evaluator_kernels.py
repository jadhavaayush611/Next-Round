import math
from decimal import Decimal

import pytest

from app.services.evaluators import (
    ConfidenceLevel,
    EvaluatorConfigError,
    PracticeEvaluationOutcome,
    SubmissionContractError,
    evaluate_mcq_practice,
    evaluate_numerical_practice,
    evaluate_self_assessed_practice,
    project_candidate_feedback,
)

# ==============================================================================
# 1. Practice MCQ Kernel Tests
# ==============================================================================


def test_practice_mcq_single_select_correct_and_no_leak() -> None:
    payload = {
        "choices": [
            {"id": "opt-a", "text": "O(n)"},
            {"id": "opt-b", "text": "O(log n)"},
            {"id": "opt-c", "text": "O(1)"},
        ],
        "multi_select": False,
    }
    config = {
        "correct_option_ids": ["opt-b"],
        "reveal_explanation_on_submit": True,
    }
    result = evaluate_mcq_practice(
        candidate_payload=payload,
        evaluator_config=config,
        submission_payload={"selected_option_ids": ["opt-b"]},
        explanation_markdown="Binary search halves the search space each step.",
        item_identifier="bin-search-complexity",
    )

    assert result.outcome == PracticeEvaluationOutcome.CORRECT
    assert result.is_objectively_evaluable is True
    assert result.counts_toward_practice_accuracy is True
    assert result.safe_facts["is_correct"] is True
    assert (
        result.revealed_explanation
        == "Binary search halves the search space each step."
    )

    projected = project_candidate_feedback(result)
    assert "correct_option_ids" not in projected
    assert "opt-b" not in projected["feedback_summary"]
    assert "opt-b" not in str(projected["safe_facts"])


def test_practice_mcq_single_select_incorrect_hides_key_and_unrevealed_explanation() -> (
    None
):
    payload = {
        "choices": [{"id": "opt-a", "text": "A"}, {"id": "opt-b", "text": "B"}],
        "multi_select": False,
    }
    config = {
        "correct_option_ids": ["opt-b"],
        "reveal_explanation_on_submit": False,
    }
    result = evaluate_mcq_practice(
        candidate_payload=payload,
        evaluator_config=config,
        submission_payload={"selected_option_ids": ["opt-a"]},
        explanation_markdown="Secret explanation",
    )

    assert result.outcome == PracticeEvaluationOutcome.INCORRECT
    assert result.safe_facts["is_correct"] is False
    assert result.revealed_explanation is None
    projected = project_candidate_feedback(result)
    assert "revealed_explanation" not in projected
    assert "opt-b" not in str(projected)


def test_practice_mcq_multi_select_partial_and_exact() -> None:
    payload = {
        "choices": [
            {"id": "c1", "text": "1"},
            {"id": "c2", "text": "2"},
            {"id": "c3", "text": "3"},
        ],
        "multi_select": True,
    }
    config = {"correct_option_ids": ["c1", "c2"]}

    partial = evaluate_mcq_practice(
        candidate_payload=payload,
        evaluator_config=config,
        submission_payload={"selected_option_ids": ["c1"]},
    )
    assert partial.outcome == PracticeEvaluationOutcome.PARTIALLY_CORRECT
    assert partial.safe_facts["is_partial"] is True
    assert partial.safe_facts["correct_count"] == 1
    assert partial.safe_facts["total_correct_required"] == 2

    exact = evaluate_mcq_practice(
        candidate_payload=payload,
        evaluator_config=config,
        submission_payload={"selected_option_ids": ["c2", "c1"]},
    )
    assert exact.outcome == PracticeEvaluationOutcome.CORRECT
    assert exact.safe_facts["is_all_correct"] is True

    wrong = evaluate_mcq_practice(
        candidate_payload=payload,
        evaluator_config=config,
        submission_payload={"selected_option_ids": ["c1", "c3"]},
    )
    assert wrong.outcome == PracticeEvaluationOutcome.INCORRECT


def test_practice_mcq_submission_and_config_validation() -> None:
    payload = {
        "choices": [{"id": "a", "text": "A"}, {"id": "b", "text": "B"}],
        "multi_select": False,
    }
    config = {"correct_option_ids": ["a"]}

    with pytest.raises(SubmissionContractError):
        evaluate_mcq_practice(
            candidate_payload=payload,
            evaluator_config=config,
            submission_payload={"selected_option_ids": ["a", "b"]},
        )

    with pytest.raises(SubmissionContractError):
        evaluate_mcq_practice(
            candidate_payload=payload,
            evaluator_config=config,
            submission_payload={"selected_option_ids": ["z"]},
        )

    with pytest.raises(SubmissionContractError):
        evaluate_mcq_practice(
            candidate_payload=payload,
            evaluator_config=config,
            submission_payload={"selected_option_ids": ["a"], "extra": 1},
        )

    with pytest.raises(EvaluatorConfigError):
        evaluate_mcq_practice(
            candidate_payload=payload,
            evaluator_config={"correct_option_ids": ["missing"]},
            submission_payload={"selected_option_ids": ["a"]},
        )


# ==============================================================================
# 2. Numerical Kernel Tests
# ==============================================================================


def test_numerical_exact_decimal_precision() -> None:
    payload = {"unit": None, "expected_precision": 1}
    config = {"expected_value": "0.3", "reveal_explanation_on_submit": False}

    # Decimal('0.30') == Decimal('0.3')
    res_ok = evaluate_numerical_practice(
        candidate_payload=payload,
        evaluator_config=config,
        submission_payload={"value": "0.30"},
    )
    assert res_ok.outcome == PracticeEvaluationOutcome.CORRECT
    assert res_ok.is_objectively_evaluable is True
    assert res_ok.counts_toward_practice_accuracy is True
    assert res_ok.safe_facts["evaluation_mode"] == "exact"
    assert "expected_value" not in str(res_ok.safe_facts)
    assert "0.3" not in res_ok.feedback_summary

    res_bad = evaluate_numerical_practice(
        candidate_payload=payload,
        evaluator_config=config,
        submission_payload={"value": "0.3000001"},
    )
    assert res_bad.outcome == PracticeEvaluationOutcome.INCORRECT


def test_numerical_tolerance_abs_rel_and_combined() -> None:
    payload = {"unit": "ms"}

    # Abs tolerance only: 100 +/- 5
    cfg_abs = {"expected_value": "100", "tolerance_abs": "5", "unit": "ms"}
    assert (
        evaluate_numerical_practice(
            candidate_payload=payload,
            evaluator_config=cfg_abs,
            submission_payload={"value": "105", "unit": "MS"},
        ).outcome
        == PracticeEvaluationOutcome.CORRECT
    )
    assert (
        evaluate_numerical_practice(
            candidate_payload=payload,
            evaluator_config=cfg_abs,
            submission_payload={"value": "105.01", "unit": "ms"},
        ).outcome
        == PracticeEvaluationOutcome.INCORRECT
    )

    # Rel tolerance only: -200 with 10% => effective tol = 20
    cfg_rel = {"expected_value": "-200", "tolerance_rel": "0.10", "unit": "ms"}
    assert (
        evaluate_numerical_practice(
            candidate_payload=payload,
            evaluator_config=cfg_rel,
            submission_payload={"value": "-220", "unit": "ms"},
        ).outcome
        == PracticeEvaluationOutcome.CORRECT
    )
    assert (
        evaluate_numerical_practice(
            candidate_payload=payload,
            evaluator_config=cfg_rel,
            submission_payload={"value": "-220.1", "unit": "ms"},
        ).outcome
        == PracticeEvaluationOutcome.INCORRECT
    )

    # Both abs and rel: max(abs_tol, rel_tol * abs(expected))
    # expected=10, abs=0.5, rel=0.10 (1.0) => max(0.5, 1.0) = 1.0
    cfg_both = {
        "expected_value": "10",
        "tolerance_abs": "0.5",
        "tolerance_rel": "0.10",
        "unit": "ms",
    }
    assert (
        evaluate_numerical_practice(
            candidate_payload=payload,
            evaluator_config=cfg_both,
            submission_payload={"value": "11.0", "unit": "ms"},
        ).outcome
        == PracticeEvaluationOutcome.CORRECT
    )
    assert (
        evaluate_numerical_practice(
            candidate_payload=payload,
            evaluator_config=cfg_both,
            submission_payload={"value": "11.01", "unit": "ms"},
        ).outcome
        == PracticeEvaluationOutcome.INCORRECT
    )


def test_numerical_zero_expected_value_with_tolerances() -> None:
    payload: dict[str, object] = {}
    # Zero expected with rel only => effective tol = 0
    cfg_rel_zero = {"expected_value": "0", "tolerance_rel": "0.1"}
    assert (
        evaluate_numerical_practice(
            candidate_payload=payload,
            evaluator_config=cfg_rel_zero,
            submission_payload={"value": "0"},
        ).outcome
        == PracticeEvaluationOutcome.CORRECT
    )
    assert (
        evaluate_numerical_practice(
            candidate_payload=payload,
            evaluator_config=cfg_rel_zero,
            submission_payload={"value": "0.01"},
        ).outcome
        == PracticeEvaluationOutcome.INCORRECT
    )

    # Zero expected with both abs and rel => max(0.05, 0) = 0.05
    cfg_both_zero = {
        "expected_value": Decimal("0"),
        "tolerance_abs": Decimal("0.05"),
        "tolerance_rel": Decimal("0.1"),
    }
    assert (
        evaluate_numerical_practice(
            candidate_payload=payload,
            evaluator_config=cfg_both_zero,
            submission_payload={"value": "-0.05"},
        ).outcome
        == PracticeEvaluationOutcome.CORRECT
    )


def test_numerical_unit_compatibility_and_invalid_inputs() -> None:
    payload_ms = {"unit": "ms"}
    cfg_ms = {"expected_value": "10", "unit": "ms"}

    # Unit mismatch (no implicit conversion)
    with pytest.raises(SubmissionContractError):
        evaluate_numerical_practice(
            candidate_payload=payload_ms,
            evaluator_config=cfg_ms,
            submission_payload={"value": "0.01", "unit": "s"},
        )

    # Missing required unit
    with pytest.raises(SubmissionContractError):
        evaluate_numerical_practice(
            candidate_payload=payload_ms,
            evaluator_config=cfg_ms,
            submission_payload={"value": "10"},
        )

    # Unexpected unit on unitless item
    with pytest.raises(SubmissionContractError):
        evaluate_numerical_practice(
            candidate_payload={},
            evaluator_config={"expected_value": "10"},
            submission_payload={"value": "10", "unit": "ms"},
        )

    # Non-finite and malformed submission values
    for bad_val in ["NaN", "Infinity", "-Infinity", "abc", True, math.nan, math.inf]:
        with pytest.raises(SubmissionContractError):
            evaluate_numerical_practice(
                candidate_payload={},
                evaluator_config={"expected_value": "10"},
                submission_payload={"value": bad_val},
            )

    # Negative tolerance or non-finite config
    with pytest.raises(EvaluatorConfigError):
        evaluate_numerical_practice(
            candidate_payload={},
            evaluator_config={"expected_value": "10", "tolerance_abs": "-0.1"},
            submission_payload={"value": "10"},
        )

    with pytest.raises(EvaluatorConfigError):
        evaluate_numerical_practice(
            candidate_payload={},
            evaluator_config={"expected_value": "NaN"},
            submission_payload={"value": "10"},
        )


# ==============================================================================
# 3. Self-Assessed Kernel Tests
# ==============================================================================


def test_self_assessed_completion_non_verified_and_reference_policy() -> None:
    payload = {
        "instructions": "Derive the time complexity of merge sort.",
        "self_check_prompts": ["Did you explain the recurrence relation?"],
    }
    cfg_reveal = {
        "reference_solution_markdown": "T(n) = 2T(n/2) + O(n) => O(n log n).",
        "reveal_reference_after_submit": True,
    }

    res = evaluate_self_assessed_practice(
        candidate_payload=payload,
        evaluator_config=cfg_reveal,
        submission_payload={
            "completed": True,
            "confidence_level": "medium",
            "reflection_notes": "Solved via Master Theorem.",
        },
    )
    assert res.outcome == PracticeEvaluationOutcome.SELF_COMPLETED
    assert res.is_objectively_evaluable is False
    assert res.counts_toward_practice_accuracy is False
    assert res.safe_facts["completed"] is True
    assert res.safe_facts["is_objectively_evaluable"] is False
    assert res.safe_facts["confidence_level"] == ConfidenceLevel.MEDIUM.value
    assert res.safe_facts["has_reflection_notes"] is True
    assert res.revealed_explanation == "T(n) = 2T(n/2) + O(n) => O(n log n)."

    # Hidden when reveal_reference_after_submit is False
    res_hidden = evaluate_self_assessed_practice(
        candidate_payload=payload,
        evaluator_config={
            "reference_solution_markdown": "Private reference",
            "reveal_reference_after_submit": False,
        },
        submission_payload={"completed": True},
    )
    assert res_hidden.revealed_explanation is None


def test_self_assessed_submission_validation_and_determinism() -> None:
    payload = {"instructions": "Practice trace."}
    config = {"reveal_reference_after_submit": False}

    with pytest.raises(SubmissionContractError):
        evaluate_self_assessed_practice(
            candidate_payload=payload,
            evaluator_config=config,
            submission_payload={"completed": False},
        )

    with pytest.raises(SubmissionContractError):
        evaluate_self_assessed_practice(
            candidate_payload=payload,
            evaluator_config=config,
            submission_payload={"completed": True, "confidence_level": "CERTAIN"},
        )

    with pytest.raises(SubmissionContractError):
        evaluate_self_assessed_practice(
            candidate_payload=payload,
            evaluator_config=config,
            submission_payload={
                "completed": True,
                "reflection_notes": "bad\x00null",
            },
        )

    # Determinism check
    r1 = evaluate_self_assessed_practice(
        candidate_payload=payload,
        evaluator_config=config,
        submission_payload={"completed": True, "confidence_level": "HIGH"},
    )
    r2 = evaluate_self_assessed_practice(
        candidate_payload=payload,
        evaluator_config=config,
        submission_payload={"completed": True, "confidence_level": "HIGH"},
    )
    assert r1 == r2
