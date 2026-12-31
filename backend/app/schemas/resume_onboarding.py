import enum
import uuid
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.candidate_claim import ClaimType
from app.schemas.candidate_claim import JSON_POINTER_REGEX, CandidateClaimResponse
from app.schemas.candidate_skill import CandidateSkillResponse

MAX_ONBOARDING_CLAIM_TEXT_LENGTH = 4000


class SkillMappingStatus(enum.StrEnum):
    """Deterministic skill-resolution status for a previewed resume claim."""

    MATCHED = "MATCHED"
    UNMAPPED = "UNMAPPED"
    AMBIGUOUS = "AMBIGUOUS"
    NOT_APPLICABLE = "NOT_APPLICABLE"


class ResumeOnboardingPreviewItem(BaseModel):
    """Single claim candidate extracted from a READY ResumeParse snapshot."""

    model_config = ConfigDict(extra="forbid")

    canonical_path: str
    claim_type: ClaimType
    claim_text: str
    suggested_skill_id: uuid.UUID | None = None
    suggested_skill_name: str | None = None
    mapping_status: SkillMappingStatus
    already_confirmed: bool = False
    existing_claim_id: uuid.UUID | None = None


class ResumeOnboardingPreviewResponse(BaseModel):
    """Read-only preview of extractable claims from a READY ResumeParse snapshot."""

    model_config = ConfigDict(extra="forbid")

    resume_id: uuid.UUID
    resume_parse_id: uuid.UUID
    resume_version: int
    parser_version: str
    schema_version: str
    items: list[ResumeOnboardingPreviewItem]
    total_items: int


class ResumeOnboardingConfirmItem(BaseModel):
    """Single candidate-selected resume claim submitted for confirmation."""

    model_config = ConfigDict(extra="forbid")

    canonical_path: str
    claim_type: ClaimType
    claim_text: str
    skill_id: uuid.UUID | None = None

    @field_validator("canonical_path", mode="before")
    @classmethod
    def validate_canonical_path(cls, v: Any) -> str:
        if not isinstance(v, str):
            raise ValueError("canonical_path must be a string.")
        stripped = v.strip()
        if not stripped or not stripped.startswith("/"):
            raise ValueError(
                "canonical_path must follow JSON Pointer syntax starting with '/'."
            )
        if not JSON_POINTER_REGEX.match(stripped):
            raise ValueError("canonical_path contains invalid JSON Pointer syntax.")
        return stripped

    @field_validator("claim_text", mode="before")
    @classmethod
    def validate_claim_text(cls, v: Any) -> str:
        if not isinstance(v, str):
            raise ValueError("claim_text must be a string.")
        stripped = v.strip()
        if not stripped:
            raise ValueError("claim_text cannot be empty.")
        if len(stripped) > MAX_ONBOARDING_CLAIM_TEXT_LENGTH:
            raise ValueError(
                f"claim_text exceeds maximum length of {MAX_ONBOARDING_CLAIM_TEXT_LENGTH} characters."
            )
        return stripped

    @model_validator(mode="after")
    def validate_skill_mapping_type(self) -> "ResumeOnboardingConfirmItem":
        if self.skill_id is not None and self.claim_type != ClaimType.SKILL:
            raise ValueError("skill_id is only allowed when claim_type is SKILL.")
        return self


class ResumeOnboardingConfirmRequest(BaseModel):
    """Payload to confirm selected claims from a specific READY ResumeParse snapshot."""

    model_config = ConfigDict(extra="forbid")

    resume_parse_id: uuid.UUID
    claims: list[ResumeOnboardingConfirmItem] = Field(..., min_length=1, max_length=200)


class ResumeOnboardingConfirmResponse(BaseModel):
    """Result of candidate-confirmed resume claim and skill materialization."""

    model_config = ConfigDict(extra="forbid")

    resume_id: uuid.UUID
    resume_parse_id: uuid.UUID
    created_claims_count: int
    reused_claims_count: int
    created_skills_count: int
    reused_skills_count: int
    created_skill_evidence_count: int
    claims: list[CandidateClaimResponse]
    skills: list[CandidateSkillResponse]
