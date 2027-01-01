import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.competency import CompetencyDimension
from app.models.taxonomy import PrerequisiteType


class DisciplineResponse(BaseModel):
    """Candidate-facing representation of an EngineeringDiscipline."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    identifier: str
    name: str
    description: str
    is_active: bool
    created_at: datetime
    updated_at: datetime


class DisciplineLinkSummary(BaseModel):
    """Discipline membership metadata for a Subject."""

    model_config = ConfigDict(from_attributes=True)

    discipline_id: uuid.UUID
    discipline_identifier: str
    discipline_name: str
    order_index: int
    is_core: bool


class SubjectResponse(BaseModel):
    """Candidate-facing representation of a Subject with discipline memberships."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    identifier: str
    name: str
    description: str
    is_active: bool
    disciplines: list[DisciplineLinkSummary] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class TopicSummaryResponse(BaseModel):
    """Candidate-facing summary of a Topic."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    subject_id: uuid.UUID
    subject_identifier: str
    subject_name: str
    identifier: str
    name: str
    description: str
    order_index: int
    is_active: bool
    created_at: datetime
    updated_at: datetime


class SkillMappingItem(BaseModel):
    """Canonical Skill mapped to a Topic (reuses existing Skill catalog)."""

    model_config = ConfigDict(from_attributes=True)

    skill_id: uuid.UUID
    canonical_name: str
    category: str


class CompetencyMappingItem(BaseModel):
    """Existing Competency referenced by a Topic's LearningObjectives."""

    model_config = ConfigDict(from_attributes=True)

    competency_id: uuid.UUID
    identifier: str
    name: str
    description: str
    dimension: CompetencyDimension
    skill_id: uuid.UUID
    is_active: bool


class LearningObjectiveResponse(BaseModel):
    """Learning objective under a Topic with optional existing Competency link."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    topic_id: uuid.UUID
    competency_id: uuid.UUID | None = None
    identifier: str
    title: str
    description: str
    is_active: bool
    created_at: datetime
    updated_at: datetime


class TopicPrerequisiteResponse(BaseModel):
    """Prerequisite relationship for a Topic."""

    model_config = ConfigDict(from_attributes=True)

    prerequisite_topic_id: uuid.UUID
    identifier: str
    name: str
    subject_id: uuid.UUID
    subject_identifier: str
    relationship_type: PrerequisiteType
    is_active: bool


class TopicDetailResponse(BaseModel):
    """Detailed candidate-facing view of a Topic."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    subject_id: uuid.UUID
    subject_identifier: str
    subject_name: str
    identifier: str
    name: str
    description: str
    order_index: int
    is_active: bool
    skills: list[SkillMappingItem] = Field(default_factory=list)
    learning_objectives: list[LearningObjectiveResponse] = Field(default_factory=list)
    prerequisites: list[TopicPrerequisiteResponse] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class TopicMappingsResponse(BaseModel):
    """Existing Skill and Competency mappings for a Topic."""

    model_config = ConfigDict(from_attributes=True)

    topic_id: uuid.UUID
    skills: list[SkillMappingItem] = Field(default_factory=list)
    competencies: list[CompetencyMappingItem] = Field(default_factory=list)
    learning_objectives: list[LearningObjectiveResponse] = Field(default_factory=list)


# ==============================================================================
# Admin Authoring Schemas (Phase 7.2C)
# ==============================================================================


def _normalize_identifier(value: Any, *, field_name: str = "identifier") -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    normalized = value.strip().lower()
    if not normalized:
        raise ValueError(f"{field_name} cannot be empty")
    if len(normalized) > 100:
        raise ValueError(f"{field_name} cannot exceed 100 characters")
    return normalized


def _validate_non_empty_text(
    value: Any, *, field_name: str, max_length: int | None = None
) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} cannot be empty")
    if max_length is not None and len(stripped) > max_length:
        raise ValueError(f"{field_name} cannot exceed {max_length} characters")
    return stripped


class _NonEmptyPatchModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def validate_non_empty_patch(self) -> "_NonEmptyPatchModel":
        if not self.model_fields_set:
            raise ValueError("At least one updatable field must be provided.")
        return self


class DisciplineCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    identifier: str
    name: str
    description: str
    is_active: bool = True

    @field_validator("identifier", mode="before")
    @classmethod
    def _val_identifier(cls, v: Any) -> str:
        return _normalize_identifier(v)

    @field_validator("name", mode="before")
    @classmethod
    def _val_name(cls, v: Any) -> str:
        return _validate_non_empty_text(v, field_name="name", max_length=255)

    @field_validator("description", mode="before")
    @classmethod
    def _val_description(cls, v: Any) -> str:
        return _validate_non_empty_text(v, field_name="description")


class DisciplineUpdate(_NonEmptyPatchModel):
    name: str | None = None
    description: str | None = None
    is_active: bool | None = None

    @field_validator("name", mode="before")
    @classmethod
    def _val_name(cls, v: Any) -> str:
        if v is None:
            raise ValueError("name cannot be null")
        return _validate_non_empty_text(v, field_name="name", max_length=255)

    @field_validator("description", mode="before")
    @classmethod
    def _val_description(cls, v: Any) -> str:
        if v is None:
            raise ValueError("description cannot be null")
        return _validate_non_empty_text(v, field_name="description")

    @field_validator("is_active", mode="before")
    @classmethod
    def _val_active(cls, v: Any) -> bool:
        if v is None:
            raise ValueError("is_active cannot be null")
        if not isinstance(v, bool):
            raise ValueError("is_active must be a boolean")
        return v


class SubjectCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    identifier: str
    name: str
    description: str
    is_active: bool = True

    @field_validator("identifier", mode="before")
    @classmethod
    def _val_identifier(cls, v: Any) -> str:
        return _normalize_identifier(v)

    @field_validator("name", mode="before")
    @classmethod
    def _val_name(cls, v: Any) -> str:
        return _validate_non_empty_text(v, field_name="name", max_length=255)

    @field_validator("description", mode="before")
    @classmethod
    def _val_description(cls, v: Any) -> str:
        return _validate_non_empty_text(v, field_name="description")


class SubjectUpdate(_NonEmptyPatchModel):
    name: str | None = None
    description: str | None = None
    is_active: bool | None = None

    @field_validator("name", mode="before")
    @classmethod
    def _val_name(cls, v: Any) -> str:
        if v is None:
            raise ValueError("name cannot be null")
        return _validate_non_empty_text(v, field_name="name", max_length=255)

    @field_validator("description", mode="before")
    @classmethod
    def _val_description(cls, v: Any) -> str:
        if v is None:
            raise ValueError("description cannot be null")
        return _validate_non_empty_text(v, field_name="description")

    @field_validator("is_active", mode="before")
    @classmethod
    def _val_active(cls, v: Any) -> bool:
        if v is None:
            raise ValueError("is_active cannot be null")
        if not isinstance(v, bool):
            raise ValueError("is_active must be a boolean")
        return v


class DisciplineSubjectAttach(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject_id: uuid.UUID
    order_index: int = Field(default=0, ge=0)
    is_core: bool = True


class DisciplineSubjectUpdate(_NonEmptyPatchModel):
    order_index: int | None = Field(default=None, ge=0)
    is_core: bool | None = None

    @field_validator("order_index", mode="before")
    @classmethod
    def _val_order(cls, v: Any) -> int:
        if v is None:
            raise ValueError("order_index cannot be null")
        if isinstance(v, bool) or not isinstance(v, int):
            raise ValueError("order_index must be an integer")
        return v

    @field_validator("is_core", mode="before")
    @classmethod
    def _val_core(cls, v: Any) -> bool:
        if v is None:
            raise ValueError("is_core cannot be null")
        if not isinstance(v, bool):
            raise ValueError("is_core must be a boolean")
        return v


class TopicCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject_id: uuid.UUID
    identifier: str
    name: str
    description: str
    order_index: int = Field(default=0, ge=0)
    is_active: bool = True

    @field_validator("identifier", mode="before")
    @classmethod
    def _val_identifier(cls, v: Any) -> str:
        return _normalize_identifier(v)

    @field_validator("name", mode="before")
    @classmethod
    def _val_name(cls, v: Any) -> str:
        return _validate_non_empty_text(v, field_name="name", max_length=255)

    @field_validator("description", mode="before")
    @classmethod
    def _val_description(cls, v: Any) -> str:
        return _validate_non_empty_text(v, field_name="description")


class TopicUpdate(_NonEmptyPatchModel):
    name: str | None = None
    description: str | None = None
    order_index: int | None = Field(default=None, ge=0)
    is_active: bool | None = None

    @field_validator("name", mode="before")
    @classmethod
    def _val_name(cls, v: Any) -> str:
        if v is None:
            raise ValueError("name cannot be null")
        return _validate_non_empty_text(v, field_name="name", max_length=255)

    @field_validator("description", mode="before")
    @classmethod
    def _val_description(cls, v: Any) -> str:
        if v is None:
            raise ValueError("description cannot be null")
        return _validate_non_empty_text(v, field_name="description")

    @field_validator("order_index", mode="before")
    @classmethod
    def _val_order(cls, v: Any) -> int:
        if v is None:
            raise ValueError("order_index cannot be null")
        if isinstance(v, bool) or not isinstance(v, int):
            raise ValueError("order_index must be an integer")
        return v

    @field_validator("is_active", mode="before")
    @classmethod
    def _val_active(cls, v: Any) -> bool:
        if v is None:
            raise ValueError("is_active cannot be null")
        if not isinstance(v, bool):
            raise ValueError("is_active must be a boolean")
        return v


class TopicSkillAttach(BaseModel):
    model_config = ConfigDict(extra="forbid")

    skill_id: uuid.UUID


class TopicPrerequisiteCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prerequisite_topic_id: uuid.UUID
    relationship_type: PrerequisiteType = PrerequisiteType.REQUIRED


class LearningObjectiveCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topic_id: uuid.UUID
    competency_id: uuid.UUID | None = None
    identifier: str
    title: str
    description: str
    is_active: bool = True

    @field_validator("identifier", mode="before")
    @classmethod
    def _val_identifier(cls, v: Any) -> str:
        return _normalize_identifier(v)

    @field_validator("title", mode="before")
    @classmethod
    def _val_title(cls, v: Any) -> str:
        return _validate_non_empty_text(v, field_name="title", max_length=255)

    @field_validator("description", mode="before")
    @classmethod
    def _val_description(cls, v: Any) -> str:
        return _validate_non_empty_text(v, field_name="description")


class LearningObjectiveUpdate(_NonEmptyPatchModel):
    competency_id: uuid.UUID | None = None
    title: str | None = None
    description: str | None = None
    is_active: bool | None = None

    @field_validator("title", mode="before")
    @classmethod
    def _val_title(cls, v: Any) -> str:
        if v is None:
            raise ValueError("title cannot be null")
        return _validate_non_empty_text(v, field_name="title", max_length=255)

    @field_validator("description", mode="before")
    @classmethod
    def _val_description(cls, v: Any) -> str:
        if v is None:
            raise ValueError("description cannot be null")
        return _validate_non_empty_text(v, field_name="description")

    @field_validator("is_active", mode="before")
    @classmethod
    def _val_active(cls, v: Any) -> bool:
        if v is None:
            raise ValueError("is_active cannot be null")
        if not isinstance(v, bool):
            raise ValueError("is_active must be a boolean")
        return v
