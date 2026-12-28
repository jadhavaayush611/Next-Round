import uuid
from collections.abc import Sequence

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, selectinload

from app.models.candidate_discipline import CandidateDiscipline
from app.repositories.base import BaseRepository


class CandidateDisciplineRepository(BaseRepository[CandidateDiscipline]):
    """Repository for managing CandidateDiscipline associations."""

    def __init__(self, db: Session):
        super().__init__(CandidateDiscipline, db)

    def list_by_profile_id(
        self, candidate_profile_id: uuid.UUID
    ) -> Sequence[CandidateDiscipline]:
        stmt = (
            select(self.model)
            .options(selectinload(self.model.discipline))
            .where(self.model.candidate_profile_id == candidate_profile_id)
            .order_by(
                self.model.is_primary.desc(),
                self.model.created_at.asc(),
            )
        )
        return self.db.execute(stmt).scalars().all()

    def delete_by_profile_id(self, candidate_profile_id: uuid.UUID) -> None:
        stmt = delete(self.model).where(
            self.model.candidate_profile_id == candidate_profile_id
        )
        self.db.execute(stmt)
