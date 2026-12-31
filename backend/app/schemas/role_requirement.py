import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.role_requirement import (
    RequirementImportance,
    RequirementSourceType,
    RequirementType,
)

MAX_REQUIREMENT_TEXT_LENGTH = 2000


class RoleRequirementBase(BaseModel):
    """Base schema for a role requirement."""

    skill_id: uuid.UUID | None = None
    requirement_text: str
    requirement_type: RequirementType
    importance: RequirementImportance
    source_type: RequirementSourceType

    @field_validator("requirement_text", mode="before")
    @classmethod
    def validate_requirement_text(cls, v: Any) -> str:
        """Preserve exact original text without mutation while rejecting empty or whitespace-only input."""
        if isinstance(v, str):
            if not v.strip():
                raise ValueError("Requirement text cannot be empty or whitespace-only.")
            return v
        raise ValueError("Requirement text must be a string.")


class RoleRequirementCreate(RoleRequirementBase):
    """Payload to create a role requirement for a candidate target."""

    pass


class RoleRequirementResponse(RoleRequirementBase):
    """API response schema for a role requirement."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    candidate_target_id: uuid.UUID
    created_at: datetime


class RequirementPreviewItem(RoleRequirementBase):
    """A requirement candidate extracted from a job description preview."""

    matched_skill_name: str | None = None


class RoleRequirementPreviewResponse(BaseModel):
    """Preview response of extracted requirement candidates for a CandidateTarget."""

    candidate_target_id: uuid.UUID
    requirements: list[RequirementPreviewItem]
    total_extracted: int


class RoleRequirementConfirmItem(BaseModel):
    """Single candidate-reviewed job-description requirement submitted for bulk confirmation."""

    model_config = ConfigDict(extra="forbid")

    skill_id: uuid.UUID | None = None
    requirement_text: str
    requirement_type: RequirementType
    importance: RequirementImportance

    @field_validator("requirement_text", mode="before")
    @classmethod
    def validate_requirement_text(cls, v: Any) -> str:
        """Preserve exact original text while rejecting empty or oversized input."""
        if not isinstance(v, str):
            raise ValueError("Requirement text must be a string.")
        if not v.strip():
            raise ValueError("Requirement text cannot be empty or whitespace-only.")
        if len(v) > MAX_REQUIREMENT_TEXT_LENGTH:
            raise ValueError(
                f"Requirement text exceeds maximum length of {MAX_REQUIREMENT_TEXT_LENGTH} characters."
            )
        return v

    @model_validator(mode="after")
    def validate_skill_mapping_type(self) -> "RoleRequirementConfirmItem":
        if self.skill_id is not None and self.requirement_type != RequirementType.SKILL:
            raise ValueError("skill_id is only allowed when requirement_type is SKILL.")
        return self


class RoleRequirementBulkConfirmRequest(BaseModel):
    """Bulk confirmation payload for candidate-reviewed role requirements."""

    model_config = ConfigDict(extra="forbid")

    requirements: list[RoleRequirementConfirmItem] = Field(
        ..., min_length=1, max_length=200
    )


class RoleRequirementBulkConfirmResponse(BaseModel):
    """Result of candidate-controlled bulk role requirement confirmation."""

    candidate_target_id: uuid.UUID
    created_count: int
    reused_count: int
    requirements: list[RoleRequirementResponse]
