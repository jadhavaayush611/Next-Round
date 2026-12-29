import uuid
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.learning_content import ContentStatus, LearningDifficulty
from app.models.practice import PracticeQuestionType
from app.services.practice_authoring_service import (
    MAX_ESTIMATED_MINUTES,
    PracticeItemAuthorView,
)


def _ensure_utc(v: datetime | None) -> datetime | None:
    if v is None:
        return None
    if v.tzinfo is None:
        return v.replace(tzinfo=UTC)
    return v.astimezone(UTC)


class PracticeItemAuthorCreateRequest(BaseModel):
    """Admin-only payload to create v1 DRAFT of a PracticeItem."""

    model_config = ConfigDict(extra="forbid")

    identifier: str = Field(..., min_length=1, max_length=100)
    topic_id: uuid.UUID
    learning_objective_id: uuid.UUID | None = None
    question_type: PracticeQuestionType
    title: str = Field(..., min_length=1, max_length=255)
    prompt_markdown: str = Field(..., min_length=1)
    hint_markdown: str | None = None
    difficulty: LearningDifficulty
    estimated_minutes: int | None = Field(default=None, ge=1, le=MAX_ESTIMATED_MINUTES)
    candidate_payload: dict[str, Any] = Field(default_factory=dict)
    evaluator_config: dict[str, Any] = Field(default_factory=dict)
    explanation_markdown: str | None = None


class PracticeItemAuthorUpdateRequest(BaseModel):
    """Admin-only partial update payload for a DRAFT PracticeItem."""

    model_config = ConfigDict(extra="forbid")

    topic_id: uuid.UUID | None = None
    learning_objective_id: uuid.UUID | None = None
    clear_learning_objective: bool = False
    question_type: PracticeQuestionType | None = None
    title: str | None = Field(default=None, min_length=1, max_length=255)
    prompt_markdown: str | None = Field(default=None, min_length=1)
    hint_markdown: str | None = None
    clear_hint: bool = False
    difficulty: LearningDifficulty | None = None
    estimated_minutes: int | None = Field(default=None, ge=1, le=MAX_ESTIMATED_MINUTES)
    clear_estimated_minutes: bool = False
    candidate_payload: dict[str, Any] | None = None
    evaluator_config: dict[str, Any] | None = None
    explanation_markdown: str | None = None
    clear_explanation: bool = False


class PracticeItemAuthorResponse(BaseModel):
    """Full admin-only representation of a PracticeItem including private config."""

    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    identifier: str
    version: int
    status: ContentStatus
    topic_id: uuid.UUID
    learning_objective_id: uuid.UUID | None = None
    question_type: PracticeQuestionType
    title: str
    prompt_markdown: str
    hint_markdown: str | None = None
    difficulty: LearningDifficulty
    estimated_minutes: int | None = None
    candidate_payload: dict[str, Any]
    evaluator_config: dict[str, Any]
    explanation_markdown: str | None = None
    content_hash: str
    created_by: uuid.UUID | None = None
    published_at: datetime | None = None
    archived_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    @field_validator(
        "published_at", "archived_at", "created_at", "updated_at", mode="after"
    )
    @classmethod
    def ensure_utc_timestamps(cls, v: datetime | None) -> datetime | None:
        return _ensure_utc(v)

    @classmethod
    def from_view(cls, view: PracticeItemAuthorView) -> "PracticeItemAuthorResponse":
        return cls(
            id=view.id,
            identifier=view.identifier,
            version=view.version,
            status=view.status,
            topic_id=view.topic_id,
            learning_objective_id=view.learning_objective_id,
            question_type=view.question_type,
            title=view.title,
            prompt_markdown=view.prompt_markdown,
            hint_markdown=view.hint_markdown,
            difficulty=view.difficulty,
            estimated_minutes=view.estimated_minutes,
            candidate_payload=dict(view.candidate_payload),
            evaluator_config=dict(view.evaluator_config),
            explanation_markdown=view.explanation_markdown,
            content_hash=view.content_hash,
            created_by=view.created_by,
            published_at=view.published_at,
            archived_at=view.archived_at,
            created_at=view.created_at,
            updated_at=view.updated_at,
        )


class PracticeItemAuthorListResponse(BaseModel):
    """Paginated envelope for admin authoring item listing."""

    model_config = ConfigDict(extra="forbid")

    items: list[PracticeItemAuthorResponse]
    total: int
    limit: int
    offset: int
