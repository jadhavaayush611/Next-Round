import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.session import Base

if TYPE_CHECKING:
    from app.models.candidate_profile import CandidateProfile
    from app.models.taxonomy import EngineeringDiscipline


class CandidateDiscipline(Base):
    """
    Associates a CandidateProfile with one or more EngineeringDisciplines,
    supporting at most one optional primary discipline per candidate.
    """

    __tablename__ = "candidate_disciplines"
    __table_args__ = (
        UniqueConstraint(
            "candidate_profile_id",
            "discipline_id",
            name="uq_candidate_disciplines_profile_discipline",
        ),
        Index(
            "uq_candidate_disciplines_primary_profile",
            "candidate_profile_id",
            unique=True,
            postgresql_where=text("is_primary = true"),
            sqlite_where=text("is_primary = 1"),
        ),
        Index("ix_candidate_disciplines_profile_id", "candidate_profile_id"),
        Index("ix_candidate_disciplines_discipline_id", "discipline_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    candidate_profile_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("candidate_profiles.id", ondelete="CASCADE"),
        nullable=False,
    )
    discipline_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("engineering_disciplines.id", ondelete="RESTRICT"),
        nullable=False,
    )
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )

    # Relationships
    candidate_profile: Mapped["CandidateProfile"] = relationship(
        "CandidateProfile", back_populates="disciplines"
    )
    discipline: Mapped["EngineeringDiscipline"] = relationship("EngineeringDiscipline")
