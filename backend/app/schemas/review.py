import uuid
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.assessment_task import TaskType
from app.models.evaluation import (
    CriterionDetermination,
    EvaluationRunStatus,
    ManualReviewStatus,
    ParticipationStatus,
    ReviewAssignmentStatus,
)
from app.models.evaluation_rubric import EvaluationMode
from app.schemas.evaluation_result import CriterionResultResponse


def _normalize_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _validate_unique_criterion_ids(
    criterion_reviews: list["CriterionReviewInput"],
) -> None:
    seen: set[str] = set()
    duplicates: list[str] = []
    for item in criterion_reviews:
        if item.criterion_id in seen:
            duplicates.append(item.criterion_id)
        seen.add(item.criterion_id)
    if duplicates:
        unique_dups = ", ".join(sorted(set(duplicates)))
        raise ValueError(
            f"Duplicate criterion_id entries are not allowed: {unique_dups}"
        )


# ==============================================================================
# Reviewer Access Scaffolding
# ==============================================================================


class ReviewerAccessResponse(BaseModel):
    """Minimal authenticated reviewer access verification response."""

    model_config = ConfigDict(extra="forbid")

    reviewer_id: uuid.UUID
    role: str
    authorized: bool = True


# ==============================================================================
# Queue Filters & Queue Items
# ==============================================================================


class ReviewQueueFilters(BaseModel):
    """Query filter contract for listing manual review queue items."""

    model_config = ConfigDict(extra="forbid")

    assignment_status: ReviewAssignmentStatus | None = None
    assessment_definition_id: uuid.UUID | None = None
    mine_only: bool = False
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0)


class ReviewQueueItemResponse(BaseModel):
    """
    Reviewer-safe summary of a task evaluation awaiting or undergoing manual review.
    Excludes other reviewers' IDs, candidate PII, worker/lease metadata,
    raw rubric metadata, and answer keys.
    """

    model_config = ConfigDict(extra="forbid")

    task_evaluation_id: uuid.UUID
    evaluation_run_id: uuid.UUID
    attempt_id: uuid.UUID
    assessment_definition_id: uuid.UUID
    assessment_title: str
    task_id: uuid.UUID
    task_identifier: str
    task_title: str
    task_type: TaskType
    participation_status: ParticipationStatus
    evaluation_mode: EvaluationMode
    assignment_status: ReviewAssignmentStatus
    is_assigned_to_me: bool = False
    has_my_draft: bool = False
    submitted_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    @field_validator("submitted_at", "created_at", "updated_at", mode="after")
    @classmethod
    def ensure_utc(cls, v: datetime | None) -> datetime | None:
        return _normalize_utc(v)


class ReviewQueueResponse(BaseModel):
    """Paginated list envelope for the manual review queue."""

    model_config = ConfigDict(extra="forbid")

    items: list[ReviewQueueItemResponse]
    total: int
    limit: int
    offset: int


# ==============================================================================
# Criterion & Review Draft / Submission Contracts
# ==============================================================================


class CriterionReviewInput(BaseModel):
    """Reviewer input for an individual rubric criterion within a manual review."""

    model_config = ConfigDict(extra="forbid")

    criterion_id: str = Field(
        ...,
        description="Stable identifier matching a criterion in the task rubric snapshot",
    )
    determination: CriterionDetermination
    reviewer_comments: str = Field(
        default="",
        description="Optional reviewer comments explaining the criterion determination",
    )

    @field_validator("criterion_id")
    @classmethod
    def validate_criterion_id(cls, v: str) -> str:
        stripped = v.strip()
        if not stripped:
            raise ValueError("criterion_id cannot be empty")
        return stripped


class ReviewCriterionDefinitionResponse(BaseModel):
    """Reviewer-visible rubric criterion definition without raw authoring metadata."""

    model_config = ConfigDict(extra="forbid")

    criterion_id: str
    name: str
    description: str
    eval_type: str = "QUALITATIVE"
    guidelines: list[str] = Field(default_factory=list)


class ReviewCriterionReviewResponse(BaseModel):
    """Persisted reviewer decision for an individual rubric criterion."""

    model_config = ConfigDict(extra="forbid")

    criterion_id: str
    determination: CriterionDetermination
    reviewer_comments: str
    created_at: datetime
    updated_at: datetime

    @field_validator("created_at", "updated_at", mode="after")
    @classmethod
    def ensure_utc(cls, v: datetime | None) -> datetime | None:
        return _normalize_utc(v)


class ManualReviewResponse(BaseModel):
    """Reviewer-facing representation of a manual review draft or submitted revision."""

    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    task_evaluation_id: uuid.UUID
    reviewer_id: uuid.UUID
    revision: int
    status: ManualReviewStatus
    candidate_feedback: str | None = None
    internal_notes: str | None = None
    criterion_reviews: list[ReviewCriterionReviewResponse] = Field(default_factory=list)
    submitted_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    @field_validator("submitted_at", "created_at", "updated_at", mode="after")
    @classmethod
    def ensure_utc(cls, v: datetime | None) -> datetime | None:
        return _normalize_utc(v)


class ManualReviewDraftCreate(BaseModel):
    """Request payload for creating a manual review draft."""

    model_config = ConfigDict(extra="forbid")

    candidate_feedback: str | None = Field(
        default=None,
        description="Explicit feedback shared with the candidate after review finalization",
    )
    internal_notes: str | None = Field(
        default=None,
        description="Reviewer-private notes never exposed to candidates",
    )
    criterion_reviews: list[CriterionReviewInput] = Field(
        default_factory=list,
        description="Initial criterion-level determinations for the draft",
    )

    @model_validator(mode="after")
    def validate_unique_criteria(self) -> "ManualReviewDraftCreate":
        _validate_unique_criterion_ids(self.criterion_reviews)
        return self


class ManualReviewDraftUpdate(BaseModel):
    """
    PATCH request payload for updating a manual review draft.
    - Rejects empty payloads.
    - Allows explicit null for candidate_feedback and internal_notes to clear them.
    - When criterion_reviews is supplied, it replaces the complete draft criterion set.
    """

    model_config = ConfigDict(extra="forbid")

    candidate_feedback: str | None = None
    internal_notes: str | None = None
    criterion_reviews: list[CriterionReviewInput] | None = None

    @model_validator(mode="after")
    def validate_patch_payload(self) -> "ManualReviewDraftUpdate":
        if not self.model_fields_set:
            raise ValueError(
                "Update payload cannot be empty. At least one field must be provided."
            )
        if "criterion_reviews" in self.model_fields_set:
            if self.criterion_reviews is None:
                raise ValueError(
                    "criterion_reviews cannot be null when provided; pass a list to replace the draft criterion set."
                )
            _validate_unique_criterion_ids(self.criterion_reviews)
        return self


# ==============================================================================
# Workspace, Claim, and Submission Responses
# ==============================================================================


class ReviewTaskWorkspaceResponse(BaseModel):
    """
    Reviewer-facing task workspace containing sanitized task/submission snapshots,
    rubric criteria, read-only automated results, and the caller's own review drafts/history.
    Never exposes raw rubric_metadata, answer keys, other reviewers' IDs/notes,
    candidate identity, or worker/lease fields.
    """

    model_config = ConfigDict(extra="forbid")

    task_evaluation_id: uuid.UUID
    evaluation_run_id: uuid.UUID
    attempt_id: uuid.UUID
    assessment_definition_id: uuid.UUID
    assessment_title: str
    task_id: uuid.UUID
    task_identifier: str
    task_title: str
    task_prompt: str
    task_type: TaskType
    participation_status: ParticipationStatus
    evaluation_mode: EvaluationMode
    assignment_status: ReviewAssignmentStatus
    is_assigned_to_me: bool = False
    is_manual_complete: bool
    task_payload: dict[str, Any] = Field(default_factory=dict)
    submission_payload: dict[str, Any] = Field(default_factory=dict)
    rubric_criteria: list[ReviewCriterionDefinitionResponse] = Field(
        default_factory=list
    )
    automated_results: list[CriterionResultResponse] = Field(default_factory=list)
    reviewer_instructions: str | None = None
    active_draft: ManualReviewResponse | None = None
    submitted_reviews: list[ManualReviewResponse] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime

    @field_validator("created_at", "updated_at", mode="after")
    @classmethod
    def ensure_utc(cls, v: datetime | None) -> datetime | None:
        return _normalize_utc(v)


class ReviewClaimResponse(BaseModel):
    """Response returned when a reviewer claims a task evaluation for manual review."""

    model_config = ConfigDict(extra="forbid")

    task_evaluation_id: uuid.UUID
    assignment_status: ReviewAssignmentStatus
    assigned_reviewer_id: uuid.UUID
    claimed_at: datetime

    @field_validator("claimed_at", mode="after")
    @classmethod
    def ensure_utc(cls, v: datetime | None) -> datetime | None:
        return _normalize_utc(v)


class ManualReviewSubmitResponse(BaseModel):
    """Response returned upon finalizing and submitting a manual review."""

    model_config = ConfigDict(extra="forbid")

    review: ManualReviewResponse
    task_evaluation_id: uuid.UUID
    assignment_status: ReviewAssignmentStatus
    is_manual_complete: bool
    evaluation_run_status: EvaluationRunStatus
    submitted_at: datetime

    @field_validator("submitted_at", mode="after")
    @classmethod
    def ensure_utc(cls, v: datetime | None) -> datetime | None:
        return _normalize_utc(v)
