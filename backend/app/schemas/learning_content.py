import re
import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.learning_content import (
    ContentStatus,
    ExternalAccessType,
    ExternalResourceType,
    LearningDifficulty,
    ResourceAvailabilityStatus,
    StudyMaterialType,
)
from app.utils.url_validator import normalize_and_validate_url

MAX_STUDY_MATERIAL_BODY_BYTES = 256 * 1024  # 256 KB UTF-8
IDENTIFIER_REGEX = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def validate_safe_text(
    value: str,
    *,
    field_name: str,
    allow_newlines: bool = True,
    max_utf8_bytes: int | None = None,
) -> str:
    """Rejects null bytes, disallowed control characters, empty strings, and oversized bodies."""
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string.")
    if "\x00" in value:
        raise ValueError(f"{field_name} must not contain null bytes.")
    for ch in value:
        code = ord(ch)
        if code == 127 or (
            code < 32 and (not allow_newlines or ch not in ("\n", "\r", "\t"))
        ):
            raise ValueError(f"{field_name} contains disallowed control characters.")
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} cannot be empty.")
    if max_utf8_bytes is not None:
        byte_len = len(value.encode("utf-8"))
        if byte_len > max_utf8_bytes:
            raise ValueError(
                f"{field_name} exceeds maximum size of {max_utf8_bytes} bytes."
            )
    return stripped


def validate_identifier_slug(value: str) -> str:
    cleaned = validate_safe_text(
        value, field_name="identifier", allow_newlines=False
    ).lower()
    if len(cleaned) > 100:
        raise ValueError("identifier exceeds maximum length of 100 characters.")
    if not IDENTIFIER_REGEX.match(cleaned):
        raise ValueError(
            "identifier must be a lowercase alphanumeric slug separated by single hyphens."
        )
    return cleaned


# ==============================================================================
# Candidate-Facing Schemas (Read-Only, Published Content Only)
# ==============================================================================


class StudyMaterialSummaryResponse(BaseModel):
    """Candidate-facing summary of a published StudyMaterial."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    topic_id: uuid.UUID
    topic_identifier: str
    topic_name: str
    learning_objective_id: uuid.UUID | None = None
    identifier: str
    version: int
    material_type: StudyMaterialType
    title: str
    summary: str
    difficulty: LearningDifficulty
    estimated_minutes: int | None = None
    order_index: int
    published_at: datetime | None = None


class StudyMaterialDetailResponse(StudyMaterialSummaryResponse):
    """Candidate-facing full view of a published StudyMaterial."""

    body_markdown: str
    content_metadata: dict[str, Any] = Field(default_factory=dict)
    content_hash: str


class ExternalResourceTopicSummary(BaseModel):
    """Active taxonomy association for an ExternalResource."""

    model_config = ConfigDict(from_attributes=True)

    topic_id: uuid.UUID
    topic_identifier: str
    topic_name: str
    learning_objective_id: uuid.UUID | None = None
    order_index: int


class ExternalResourceResponse(BaseModel):
    """Candidate-facing representation of a published ExternalResource."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    url: str
    normalized_url: str
    title: str
    description: str
    provider: str
    resource_type: ExternalResourceType
    difficulty: LearningDifficulty
    access_type: ExternalAccessType
    availability_status: ResourceAvailabilityStatus
    last_checked_at: datetime | None = None
    topics: list[ExternalResourceTopicSummary] = Field(default_factory=list)


class TopicLearningCatalogResponse(BaseModel):
    """Combined candidate-facing learning catalog for a single active Topic."""

    model_config = ConfigDict(from_attributes=True)

    topic_id: uuid.UUID
    topic_identifier: str
    topic_name: str
    subject_id: uuid.UUID
    subject_identifier: str
    subject_name: str
    materials: list[StudyMaterialSummaryResponse] = Field(default_factory=list)
    external_resources: list[ExternalResourceResponse] = Field(default_factory=list)
    total_materials: int
    total_resources: int
    materials_limit: int
    materials_offset: int
    resources_limit: int
    resources_offset: int


# ==============================================================================
# Authoring Schemas (Admin-Only)
# ==============================================================================


class StudyMaterialCreate(BaseModel):
    """Payload to create a new DRAFT StudyMaterial (v1)."""

    model_config = ConfigDict(extra="forbid")

    topic_id: uuid.UUID
    learning_objective_id: uuid.UUID | None = None
    identifier: str
    material_type: StudyMaterialType
    title: str
    summary: str
    body_markdown: str
    difficulty: LearningDifficulty
    estimated_minutes: int | None = Field(default=None, ge=1)
    order_index: int = Field(default=0, ge=0)
    content_metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("identifier")
    @classmethod
    def check_identifier(cls, v: str) -> str:
        return validate_identifier_slug(v)

    @field_validator("title")
    @classmethod
    def check_title(cls, v: str) -> str:
        cleaned = validate_safe_text(v, field_name="title", allow_newlines=False)
        if len(cleaned) > 255:
            raise ValueError("title exceeds 255 characters.")
        return cleaned

    @field_validator("summary")
    @classmethod
    def check_summary(cls, v: str) -> str:
        return validate_safe_text(v, field_name="summary")

    @field_validator("body_markdown")
    @classmethod
    def check_body(cls, v: str) -> str:
        validate_safe_text(
            v,
            field_name="body_markdown",
            allow_newlines=True,
            max_utf8_bytes=MAX_STUDY_MATERIAL_BODY_BYTES,
        )
        return v


class StudyMaterialUpdate(BaseModel):
    """Payload to update an existing DRAFT StudyMaterial."""

    model_config = ConfigDict(extra="forbid")

    topic_id: uuid.UUID | None = None
    learning_objective_id: uuid.UUID | None = None
    clear_learning_objective: bool = False
    material_type: StudyMaterialType | None = None
    title: str | None = None
    summary: str | None = None
    body_markdown: str | None = None
    difficulty: LearningDifficulty | None = None
    estimated_minutes: int | None = Field(default=None, ge=1)
    order_index: int | None = Field(default=None, ge=0)
    content_metadata: dict[str, Any] | None = None

    @field_validator("title")
    @classmethod
    def check_title(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = validate_safe_text(v, field_name="title", allow_newlines=False)
        if len(cleaned) > 255:
            raise ValueError("title exceeds 255 characters.")
        return cleaned

    @field_validator("summary")
    @classmethod
    def check_summary(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return validate_safe_text(v, field_name="summary")

    @field_validator("body_markdown")
    @classmethod
    def check_body(cls, v: str | None) -> str | None:
        if v is None:
            return None
        validate_safe_text(
            v,
            field_name="body_markdown",
            allow_newlines=True,
            max_utf8_bytes=MAX_STUDY_MATERIAL_BODY_BYTES,
        )
        return v


class StudyMaterialRevisionCreate(BaseModel):
    """Optional overrides when creating a new DRAFT revision of an existing material."""

    model_config = ConfigDict(extra="forbid")

    topic_id: uuid.UUID | None = None
    learning_objective_id: uuid.UUID | None = None
    clear_learning_objective: bool = False
    material_type: StudyMaterialType | None = None
    title: str | None = None
    summary: str | None = None
    body_markdown: str | None = None
    difficulty: LearningDifficulty | None = None
    estimated_minutes: int | None = Field(default=None, ge=1)
    order_index: int | None = Field(default=None, ge=0)
    content_metadata: dict[str, Any] | None = None

    @field_validator("title")
    @classmethod
    def check_title(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = validate_safe_text(v, field_name="title", allow_newlines=False)
        if len(cleaned) > 255:
            raise ValueError("title exceeds 255 characters.")
        return cleaned

    @field_validator("summary")
    @classmethod
    def check_summary(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return validate_safe_text(v, field_name="summary")

    @field_validator("body_markdown")
    @classmethod
    def check_body(cls, v: str | None) -> str | None:
        if v is None:
            return None
        validate_safe_text(
            v,
            field_name="body_markdown",
            allow_newlines=True,
            max_utf8_bytes=MAX_STUDY_MATERIAL_BODY_BYTES,
        )
        return v


class StudyMaterialAuthorResponse(BaseModel):
    """Admin authoring view of a StudyMaterial across all lifecycle states."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    topic_id: uuid.UUID
    learning_objective_id: uuid.UUID | None = None
    identifier: str
    version: int
    status: ContentStatus
    material_type: StudyMaterialType
    title: str
    summary: str
    body_markdown: str
    difficulty: LearningDifficulty
    estimated_minutes: int | None = None
    order_index: int
    content_metadata: dict[str, Any]
    content_hash: str
    created_by: uuid.UUID | None = None
    published_at: datetime | None = None
    archived_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class ExternalResourceTopicLinkInput(BaseModel):
    """Topic/LearningObjective association for an ExternalResource."""

    model_config = ConfigDict(extra="forbid")

    topic_id: uuid.UUID
    learning_objective_id: uuid.UUID | None = None
    order_index: int = Field(default=0, ge=0)


class ExternalResourceCreate(BaseModel):
    """Payload to create a new DRAFT ExternalResource."""

    model_config = ConfigDict(extra="forbid")

    url: str
    title: str
    description: str
    provider: str
    resource_type: ExternalResourceType
    difficulty: LearningDifficulty
    access_type: ExternalAccessType = ExternalAccessType.FREE
    availability_status: ResourceAvailabilityStatus = (
        ResourceAvailabilityStatus.UNVERIFIED
    )
    topics: list[ExternalResourceTopicLinkInput] = Field(default_factory=list)

    @field_validator("url")
    @classmethod
    def check_url(cls, v: str) -> str:
        normalize_and_validate_url(v, source_type=None)
        return v.strip()

    @field_validator("title")
    @classmethod
    def check_title(cls, v: str) -> str:
        cleaned = validate_safe_text(v, field_name="title", allow_newlines=False)
        if len(cleaned) > 255:
            raise ValueError("title exceeds 255 characters.")
        return cleaned

    @field_validator("description")
    @classmethod
    def check_description(cls, v: str) -> str:
        return validate_safe_text(v, field_name="description")

    @field_validator("provider")
    @classmethod
    def check_provider(cls, v: str) -> str:
        cleaned = validate_safe_text(v, field_name="provider", allow_newlines=False)
        if len(cleaned) > 100:
            raise ValueError("provider exceeds 100 characters.")
        return cleaned


class ExternalResourceUpdate(BaseModel):
    """Payload to update an ExternalResource's metadata or topic associations."""

    model_config = ConfigDict(extra="forbid")

    url: str | None = None
    title: str | None = None
    description: str | None = None
    provider: str | None = None
    resource_type: ExternalResourceType | None = None
    difficulty: LearningDifficulty | None = None
    access_type: ExternalAccessType | None = None
    topics: list[ExternalResourceTopicLinkInput] | None = None

    @field_validator("url")
    @classmethod
    def check_url(cls, v: str | None) -> str | None:
        if v is None:
            return None
        normalize_and_validate_url(v, source_type=None)
        return v.strip()

    @field_validator("title")
    @classmethod
    def check_title(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = validate_safe_text(v, field_name="title", allow_newlines=False)
        if len(cleaned) > 255:
            raise ValueError("title exceeds 255 characters.")
        return cleaned

    @field_validator("description")
    @classmethod
    def check_description(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return validate_safe_text(v, field_name="description")

    @field_validator("provider")
    @classmethod
    def check_provider(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = validate_safe_text(v, field_name="provider", allow_newlines=False)
        if len(cleaned) > 100:
            raise ValueError("provider exceeds 100 characters.")
        return cleaned


class ExternalResourceAvailabilityUpdate(BaseModel):
    """Payload to update external resource availability metadata."""

    model_config = ConfigDict(extra="forbid")

    availability_status: ResourceAvailabilityStatus
    last_checked_at: datetime | None = None


class ExternalResourceArchiveRequest(BaseModel):
    """Optional archival reason when archiving an ExternalResource."""

    model_config = ConfigDict(extra="forbid")

    archived_reason: str | None = None

    @field_validator("archived_reason")
    @classmethod
    def check_reason(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return validate_safe_text(v, field_name="archived_reason")


class ExternalResourceAuthorResponse(BaseModel):
    """Admin authoring view of an ExternalResource."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    url: str
    normalized_url: str
    title: str
    description: str
    provider: str
    resource_type: ExternalResourceType
    difficulty: LearningDifficulty
    access_type: ExternalAccessType
    status: ContentStatus
    availability_status: ResourceAvailabilityStatus
    last_checked_at: datetime | None = None
    archived_reason: str | None = None
    archived_at: datetime | None = None
    created_by: uuid.UUID | None = None
    created_at: datetime
    updated_at: datetime
    topics: list[ExternalResourceTopicSummary] = Field(default_factory=list)
