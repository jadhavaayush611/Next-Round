import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, model_validator


class CandidateDisciplineItemResponse(BaseModel):
    """Single discipline selection for a candidate profile."""

    model_config = ConfigDict(from_attributes=True)

    discipline_id: uuid.UUID
    identifier: str
    name: str
    description: str
    is_primary: bool
    is_active: bool
    created_at: datetime


class CandidateDisciplinesResponse(BaseModel):
    """Current discipline selections for the authenticated candidate."""

    model_config = ConfigDict(from_attributes=True)

    disciplines: list[CandidateDisciplineItemResponse] = Field(default_factory=list)
    primary_discipline_id: uuid.UUID | None = None


class CandidateDisciplinesUpdate(BaseModel):
    """Payload to atomically replace candidate discipline selections."""

    model_config = ConfigDict(extra="forbid")

    discipline_ids: list[uuid.UUID] = Field(default_factory=list)
    primary_discipline_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def validate_primary_in_selection(self) -> "CandidateDisciplinesUpdate":
        # Deduplicate preserving order
        seen: set[uuid.UUID] = set()
        deduped: list[uuid.UUID] = []
        for did in self.discipline_ids:
            if did not in seen:
                seen.add(did)
                deduped.append(did)
        self.discipline_ids = deduped

        if self.primary_discipline_id is not None:
            if self.primary_discipline_id not in seen:
                raise ValueError(
                    "primary_discipline_id must be included in discipline_ids."
                )
        return self
