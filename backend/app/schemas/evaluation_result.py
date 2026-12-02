import uuid
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.assessment_attempt import AttemptStatus
from app.models.assessment_task import TaskType
from app.models.evaluation import (
    CriterionDetermination,
    EvaluationRunStatus,
    ParticipationStatus,
)
from app.models.evaluation_rubric import EvaluationMode

# ==============================================================================
# Safe Observed Facts Allowlist
# ==============================================================================

SAFE_OBSERVED_FACTS_KEYS: frozenset[str] = frozenset(
    {
        "attempted",
        "selected_count",
        "unique_selected_count",
        "is_conforming",
    }
)


def sanitize_observed_facts(facts: dict[str, Any] | None) -> dict[str, Any]:
    """
    Sanitizes candidate-facing observed facts by strictly allowlisting non-sensitive
    quantitative counters and validation flags. Drops all internal authoring, key,
    or unexpected properties.
    """
    if not isinstance(facts, dict):
        return {}
    return {k: v for k, v in facts.items() if k in SAFE_OBSERVED_FACTS_KEYS}


# ==============================================================================
# Candidate-Facing Evaluation Result Schemas
# ==============================================================================


class CriterionResultResponse(BaseModel):
    """
    Candidate-safe outcome for an individual evaluation criterion.
    Strictly qualitative determination and candidate rationale without numerical scoring.
    """

    model_config = ConfigDict(extra="forbid")

    criterion_id: str
    name: str | None = None
    description: str | None = None
    determination: CriterionDetermination
    rationale: str
    observed_facts: dict[str, Any] = Field(default_factory=dict)
    is_final: bool


class TaskEvaluationResultResponse(BaseModel):
    """
    Candidate-safe task-level evaluation result.
    Sanitizes task payload and suppresses reviewer identity, private notes, and answer keys.
    """

    model_config = ConfigDict(extra="forbid")

    task_id: uuid.UUID
    task_identifier: str
    order_index: int
    title: str
    task_type: TaskType
    participation_status: ParticipationStatus
    evaluation_mode: EvaluationMode
    is_final: bool
    task_payload: dict[str, Any] = Field(default_factory=dict)
    summary: str | None = None
    candidate_feedback: str | None = None
    criteria: list[CriterionResultResponse] = Field(default_factory=list)


class AttemptEvaluationSummaryResponse(BaseModel):
    """
    High-level candidate-safe evaluation summary for an assessment attempt.
    Tracks overall evaluation lifecycle state, completion timestamps, and qualitative counts.
    Never exposes internal error messages or worker leasing data.
    """

    model_config = ConfigDict(extra="forbid")

    attempt_id: uuid.UUID
    assessment_definition_id: uuid.UUID
    assessment_title: str
    attempt_status: AttemptStatus
    evaluation_status: EvaluationRunStatus | None = None
    run_number: int | None = None
    is_final: bool
    total_tasks: int
    evaluated_tasks: int
    submitted_at: datetime | None = None
    evaluated_at: datetime | None = None
    determinations_summary: dict[str, int] = Field(default_factory=dict)

    @field_validator("submitted_at", "evaluated_at", mode="after")
    @classmethod
    def ensure_utc(cls, v: datetime | None) -> datetime | None:
        if v is None:
            return None
        if v.tzinfo is None:
            return v.replace(tzinfo=UTC)
        return v.astimezone(UTC)


class AttemptEvaluationDetailResponse(BaseModel):
    """
    Complete candidate-safe evaluation result envelope containing summary
    and ordered task-level outcomes.
    """

    model_config = ConfigDict(extra="forbid")

    summary: AttemptEvaluationSummaryResponse
    tasks: list[TaskEvaluationResultResponse] = Field(default_factory=list)
