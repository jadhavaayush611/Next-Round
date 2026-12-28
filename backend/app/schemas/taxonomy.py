import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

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
