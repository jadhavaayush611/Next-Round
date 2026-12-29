import uuid
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.learning_content import LearningDifficulty
from app.models.practice import (
    PracticeAttemptStatus,
    PracticeOutcome,
    PracticeQuestionType,
    PracticeSessionStatus,
)
from app.services.practice_service import (
    MAX_SESSION_ITEMS,
    PracticeAttemptView,
    PracticeEvaluationView,
    PracticeItemView,
    PracticeSessionItemView,
    PracticeSessionView,
    PracticeSubmissionResult,
)


def _ensure_utc(v: datetime | None) -> datetime | None:
    if v is None:
        return None
    if v.tzinfo is None:
        return v.replace(tzinfo=UTC)
    return v.astimezone(UTC)


# ==============================================================================
# Candidate-Safe Response Schemas (Strictly omits evaluator_config & secrets)
# ==============================================================================


class PracticeItemResponse(BaseModel):
    """Candidate-safe representation of a published PracticeItem."""

    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    identifier: str
    version: int
    topic_id: uuid.UUID
    learning_objective_id: uuid.UUID | None = None
    question_type: PracticeQuestionType
    title: str
    prompt_markdown: str
    hint_markdown: str | None = None
    difficulty: LearningDifficulty
    estimated_minutes: int | None = None
    candidate_payload: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def from_view(cls, view: PracticeItemView) -> "PracticeItemResponse":
        return cls(
            id=view.id,
            identifier=view.identifier,
            version=view.version,
            topic_id=view.topic_id,
            learning_objective_id=view.learning_objective_id,
            question_type=view.question_type,
            title=view.title,
            prompt_markdown=view.prompt_markdown,
            hint_markdown=view.hint_markdown,
            difficulty=view.difficulty,
            estimated_minutes=view.estimated_minutes,
            candidate_payload=dict(view.candidate_payload),
        )


class PracticeItemListResponse(BaseModel):
    """Paginated envelope for candidate practice item discovery."""

    model_config = ConfigDict(extra="forbid")

    items: list[PracticeItemResponse]
    total: int
    limit: int
    offset: int


class PracticeSessionItemResponse(BaseModel):
    """Candidate-safe pinned item within a PracticeSession."""

    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    order_index: int
    item: PracticeItemResponse

    @classmethod
    def from_view(cls, view: PracticeSessionItemView) -> "PracticeSessionItemResponse":
        return cls(
            id=view.id,
            order_index=view.order_index,
            item=PracticeItemResponse.from_view(view.item),
        )


class PracticeEvaluationResponse(BaseModel):
    """Candidate-safe deterministic evaluation outcome for a PracticeAttempt."""

    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    attempt_id: uuid.UUID
    outcome: PracticeOutcome
    is_objectively_evaluable: bool
    counts_toward_practice_accuracy: bool
    evaluator_version: str
    feedback_summary: str
    safe_facts: dict[str, Any] = Field(default_factory=dict)
    revealed_explanation: str | None = None
    evaluated_at: datetime

    @field_validator("evaluated_at", mode="after")
    @classmethod
    def ensure_utc_evaluated_at(cls, v: datetime) -> datetime:
        res = _ensure_utc(v)
        assert res is not None
        return res

    @classmethod
    def from_view(cls, view: PracticeEvaluationView) -> "PracticeEvaluationResponse":
        raw_facts = view.feedback_details.get("safe_facts")
        safe_facts = dict(raw_facts) if isinstance(raw_facts, dict) else {}
        raw_explanation = view.feedback_details.get("revealed_explanation")
        revealed_explanation = (
            raw_explanation if isinstance(raw_explanation, str) else None
        )
        return cls(
            id=view.id,
            attempt_id=view.attempt_id,
            outcome=view.outcome,
            is_objectively_evaluable=view.is_objectively_evaluable,
            counts_toward_practice_accuracy=view.counts_toward_practice_accuracy,
            evaluator_version=view.evaluator_version,
            feedback_summary=view.feedback_summary,
            safe_facts=safe_facts,
            revealed_explanation=revealed_explanation,
            evaluated_at=view.evaluated_at,
        )


class PracticeAttemptResponse(BaseModel):
    """Candidate-safe PracticeAttempt with synchronous evaluation."""

    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    session_id: uuid.UUID
    practice_item_id: uuid.UUID
    attempt_number: int
    status: PracticeAttemptStatus
    response_payload: dict[str, Any]
    idempotency_key: str | None = None
    submitted_at: datetime
    evaluation: PracticeEvaluationResponse

    @field_validator("submitted_at", mode="after")
    @classmethod
    def ensure_utc_submitted_at(cls, v: datetime) -> datetime:
        res = _ensure_utc(v)
        assert res is not None
        return res

    @classmethod
    def from_view(cls, view: PracticeAttemptView) -> "PracticeAttemptResponse":
        return cls(
            id=view.id,
            session_id=view.session_id,
            practice_item_id=view.practice_item_id,
            attempt_number=view.attempt_number,
            status=view.status,
            response_payload=dict(view.response_payload),
            idempotency_key=view.idempotency_key,
            submitted_at=view.submitted_at,
            evaluation=PracticeEvaluationResponse.from_view(view.evaluation),
        )


class PracticeSessionResponse(BaseModel):
    """Candidate-safe PracticeSession detail (omits internal user_id)."""

    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    discipline_id: uuid.UUID | None = None
    subject_id: uuid.UUID | None = None
    topic_id: uuid.UUID | None = None
    learning_objective_id: uuid.UUID | None = None
    status: PracticeSessionStatus
    title: str | None = None
    started_at: datetime
    completed_at: datetime | None = None
    abandoned_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    items: list[PracticeSessionItemResponse] = Field(default_factory=list)
    attempts: list[PracticeAttemptResponse] = Field(default_factory=list)

    @field_validator(
        "started_at",
        "completed_at",
        "abandoned_at",
        "created_at",
        "updated_at",
        mode="after",
    )
    @classmethod
    def ensure_utc_timestamps(cls, v: datetime | None) -> datetime | None:
        return _ensure_utc(v)

    @classmethod
    def from_view(cls, view: PracticeSessionView) -> "PracticeSessionResponse":
        return cls(
            id=view.id,
            discipline_id=view.discipline_id,
            subject_id=view.subject_id,
            topic_id=view.topic_id,
            learning_objective_id=view.learning_objective_id,
            status=view.status,
            title=view.title,
            started_at=view.started_at,
            completed_at=view.completed_at,
            abandoned_at=view.abandoned_at,
            created_at=view.created_at,
            updated_at=view.updated_at,
            items=[PracticeSessionItemResponse.from_view(si) for si in view.items],
            attempts=[PracticeAttemptResponse.from_view(att) for att in view.attempts],
        )


class PracticeSessionListResponse(BaseModel):
    """Paginated envelope for candidate-owned PracticeSessions."""

    model_config = ConfigDict(extra="forbid")

    items: list[PracticeSessionResponse]
    total: int
    limit: int
    offset: int


class PracticeSubmissionResponse(BaseModel):
    """Response returned upon submitting a practice attempt."""

    model_config = ConfigDict(extra="forbid")

    attempt: PracticeAttemptResponse
    idempotent_replay: bool

    @classmethod
    def from_result(
        cls, result: PracticeSubmissionResult
    ) -> "PracticeSubmissionResponse":
        return cls(
            attempt=PracticeAttemptResponse.from_view(result.attempt),
            idempotent_replay=result.idempotent_replay,
        )


# ==============================================================================
# Request Schemas
# ==============================================================================


class PracticeSessionCreateRequest(BaseModel):
    """
    Request payload to initialize a PracticeSession using either explicit
    practice_item_ids OR taxonomy/filter selection.
    """

    model_config = ConfigDict(extra="forbid")

    practice_item_ids: list[uuid.UUID] | None = Field(
        default=None,
        description="Explicit list of published PracticeItem UUIDs to pin in order",
    )
    discipline_id: uuid.UUID | None = None
    subject_id: uuid.UUID | None = None
    topic_id: uuid.UUID | None = None
    learning_objective_id: uuid.UUID | None = None
    question_type: PracticeQuestionType | None = None
    difficulty: LearningDifficulty | None = None
    title: str | None = Field(default=None, max_length=255)
    limit: int | None = Field(default=None, ge=1, le=MAX_SESSION_ITEMS)

    @model_validator(mode="after")
    def validate_selection_mode(self) -> "PracticeSessionCreateRequest":
        if self.practice_item_ids is not None and (
            self.question_type is not None
            or self.difficulty is not None
            or self.limit is not None
        ):
            raise ValueError(
                "Cannot combine explicit practice_item_ids with filter-only parameters "
                "(question_type, difficulty, limit)."
            )
        return self


class PracticeAttemptSubmitRequest(BaseModel):
    """Request payload for submitting a candidate response to a pinned item."""

    model_config = ConfigDict(extra="forbid")

    response_payload: dict[str, Any]
    idempotency_key: str | None = Field(default=None, max_length=100)
