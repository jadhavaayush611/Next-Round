import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.candidate_discipline import CandidateDiscipline
from app.models.candidate_profile import CandidateProfile
from app.models.user import User
from app.repositories.candidate_discipline import CandidateDisciplineRepository
from app.repositories.candidate_profile import CandidateProfileRepository
from app.repositories.taxonomy import EngineeringDisciplineRepository
from app.schemas.candidate_discipline import (
    CandidateDisciplineItemResponse,
    CandidateDisciplinesResponse,
    CandidateDisciplinesUpdate,
)


class CandidateDisciplineError(Exception):
    """Base exception for candidate discipline selection errors."""


class CandidateProfileNotFoundError(CandidateDisciplineError):
    """Raised when the authenticated user has no CandidateProfile."""


class InvalidDisciplineSelectionError(CandidateDisciplineError):
    """Raised when selected disciplines are nonexistent or inactive."""


class CandidateDisciplineService:
    """
    Domain service managing candidate-owned engineering discipline selections.
    Supports multiple disciplines, at most one optional primary discipline,
    and empty selections without requiring discipline enrollment.
    """

    def __init__(self, db: Session):
        self.db = db
        self.profile_repo = CandidateProfileRepository(db)
        self.discipline_repo = EngineeringDisciplineRepository(db)
        self.candidate_discipline_repo = CandidateDisciplineRepository(db)

    def get_candidate_disciplines(self, user: User) -> CandidateDisciplinesResponse:
        """
        Return the candidate's current discipline selections.
        Returns an empty selection if the user has no profile or no disciplines selected.
        """
        profile = self.profile_repo.get_by_user_id(user.id)
        if profile is None:
            return CandidateDisciplinesResponse(
                disciplines=[],
                primary_discipline_id=None,
            )

        records = self.candidate_discipline_repo.list_by_profile_id(profile.id)
        return self._build_response(records)

    def replace_candidate_disciplines(
        self,
        user: User,
        payload: CandidateDisciplinesUpdate,
    ) -> CandidateDisciplinesResponse:
        """
        Atomically replace the authenticated candidate's discipline selections.
        """
        profile = self._lock_candidate_profile(user.id)
        if profile is None:
            raise CandidateProfileNotFoundError(
                "Candidate profile not found. Create a candidate profile first."
            )

        discipline_ids = payload.discipline_ids
        if discipline_ids:
            found = self.discipline_repo.get_by_ids(discipline_ids)
            found_map = {d.id: d for d in found}

            missing = [str(did) for did in discipline_ids if did not in found_map]
            if missing:
                raise InvalidDisciplineSelectionError(
                    f"Unknown engineering discipline IDs: {', '.join(missing)}"
                )

            inactive = [
                found_map[did].identifier
                for did in discipline_ids
                if not found_map[did].is_active
            ]
            if inactive:
                raise InvalidDisciplineSelectionError(
                    f"Inactive engineering disciplines cannot be selected: {', '.join(inactive)}"
                )

        # Atomic replacement inside service-owned transaction
        self.candidate_discipline_repo.delete_by_profile_id(profile.id)
        self.db.flush()

        for did in discipline_ids:
            self.db.add(
                CandidateDiscipline(
                    candidate_profile_id=profile.id,
                    discipline_id=did,
                    is_primary=(did == payload.primary_discipline_id),
                )
            )

        self.db.commit()
        records = self.candidate_discipline_repo.list_by_profile_id(profile.id)
        return self._build_response(records)

    def _is_postgres(self) -> bool:
        bind = self.db.get_bind()
        return bind is not None and bind.dialect.name == "postgresql"

    def _lock_candidate_profile(self, user_id: uuid.UUID) -> CandidateProfile | None:
        stmt = select(CandidateProfile).where(CandidateProfile.user_id == user_id)
        if self._is_postgres():
            stmt = stmt.with_for_update()
        return self.db.execute(stmt).scalar_one_or_none()

    @staticmethod
    def _build_response(
        records: Sequence[CandidateDiscipline],
    ) -> CandidateDisciplinesResponse:
        items: list[CandidateDisciplineItemResponse] = []
        primary_id: uuid.UUID | None = None

        for rec in records:
            if rec.is_primary:
                primary_id = rec.discipline_id
            items.append(
                CandidateDisciplineItemResponse(
                    discipline_id=rec.discipline.id,
                    identifier=rec.discipline.identifier,
                    name=rec.discipline.name,
                    description=rec.discipline.description,
                    is_primary=rec.is_primary,
                    is_active=rec.discipline.is_active,
                    created_at=rec.created_at,
                )
            )

        return CandidateDisciplinesResponse(
            disciplines=items,
            primary_discipline_id=primary_id,
        )
