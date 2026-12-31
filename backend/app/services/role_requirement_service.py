import uuid

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.candidate_target import CandidateTarget
from app.models.role_requirement import (
    RequirementImportance,
    RequirementSourceType,
    RequirementType,
    RoleRequirement,
)
from app.models.user import User
from app.repositories.candidate_profile import CandidateProfileRepository
from app.repositories.candidate_target import CandidateTargetRepository
from app.repositories.role_requirement import RoleRequirementRepository
from app.repositories.skill import SkillRepository
from app.schemas.role_requirement import (
    RoleRequirementBulkConfirmRequest,
    RoleRequirementBulkConfirmResponse,
    RoleRequirementConfirmItem,
    RoleRequirementCreate,
    RoleRequirementPreviewResponse,
    RoleRequirementResponse,
)
from app.services.role_requirement_parser import RoleRequirementParser
from app.services.skill_service import SkillService


class RoleRequirementService:
    """
    Candidate-scoped service for managing CandidateTarget role requirements.
    Preserves exact original requirement text, enforces canonical skill validation,
    and isolates requirements to their specific candidate target.
    """

    def __init__(self, db: Session):
        self.db = db
        self.requirement_repo = RoleRequirementRepository(db)
        self.target_repo = CandidateTargetRepository(db)
        self.profile_repo = CandidateProfileRepository(db)
        self.skill_repo = SkillRepository(db)

    def _get_validated_target(
        self, user: User, target_id: uuid.UUID
    ) -> CandidateTarget:
        """
        Validate that the target exists and is owned by the authenticated candidate.
        Returns 404 for non-existent or unowned targets to prevent info disclosure.
        """
        profile = self.profile_repo.get_by_user_id(user.id)
        if not profile:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Candidate target not found.",
            )

        target = self.target_repo.get_by_id(target_id)
        if not target or target.candidate_profile_id != profile.id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Candidate target not found.",
            )
        return target

    def create_requirement(
        self,
        user: User,
        target_id: uuid.UUID,
        req_in: RoleRequirementCreate,
    ) -> RoleRequirementResponse:
        """
        Create and persist a role requirement associated with the candidate's target.
        Enforces canonical skill catalog validation if skill_id is supplied,
        allows unmapped requirements with skill_id=None, and preserves original text.
        """
        target = self._get_validated_target(user, target_id)

        # Validate canonical skill if provided
        if req_in.skill_id is not None:
            skill = self.skill_repo.get_by_id(req_in.skill_id)
            if not skill:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Canonical skill {req_in.skill_id} not found in catalog.",
                )

        # Create role requirement preserving exact original requirement text
        role_requirement = RoleRequirement(
            candidate_target_id=target.id,
            skill_id=req_in.skill_id,
            requirement_text=req_in.requirement_text,
            requirement_type=req_in.requirement_type,
            importance=req_in.importance,
            source_type=req_in.source_type,
        )
        self.db.add(role_requirement)
        self.db.commit()
        self.db.refresh(role_requirement)

        return RoleRequirementResponse.model_validate(role_requirement)

    def list_requirements(
        self,
        user: User,
        target_id: uuid.UUID,
        requirement_type: RequirementType | None = None,
        importance: RequirementImportance | None = None,
        source_type: RequirementSourceType | None = None,
    ) -> list[RoleRequirementResponse]:
        """
        List all role requirements configured for a specific candidate target.
        """
        target = self._get_validated_target(user, target_id)
        reqs = self.requirement_repo.list_by_target(
            candidate_target_id=target.id,
            requirement_type=requirement_type,
            importance=importance,
            source_type=source_type,
        )
        return [RoleRequirementResponse.model_validate(r) for r in reqs]

    def get_requirement(
        self,
        user: User,
        target_id: uuid.UUID,
        requirement_id: uuid.UUID,
    ) -> RoleRequirementResponse:
        """
        Retrieve a specific role requirement by ID, enforcing target ownership.
        """
        target = self._get_validated_target(user, target_id)
        req = self.requirement_repo.get_by_id(requirement_id)
        if not req or req.candidate_target_id != target.id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Role requirement not found.",
            )
        return RoleRequirementResponse.model_validate(req)

    def preview_requirements(
        self, user: User, target_id: uuid.UUID
    ) -> RoleRequirementPreviewResponse:
        """
        Parse the job description stored on a candidate target into structured requirement candidates.
        Performs read-only extraction and skill catalog mapping without persisting or mutating records.
        """
        target = self._get_validated_target(user, target_id)
        if not target.job_description or not target.job_description.strip():
            return RoleRequirementPreviewResponse(
                candidate_target_id=target.id,
                requirements=[],
                total_extracted=0,
            )

        skill_service = SkillService(self.db)
        catalog_skills = skill_service.list_skills()
        parser = RoleRequirementParser()
        items = parser.parse(
            target.job_description,
            catalog_skills=catalog_skills,
            skill_resolver=skill_service.resolve_skill,
        )

        return RoleRequirementPreviewResponse(
            candidate_target_id=target.id,
            requirements=items,
            total_extracted=len(items),
        )

    def _is_postgres(self) -> bool:
        bind = self.db.get_bind()
        return bind is not None and bind.dialect.name == "postgresql"

    def _lock_target(self, target_id: uuid.UUID) -> CandidateTarget | None:
        stmt = select(CandidateTarget).where(CandidateTarget.id == target_id)
        if self._is_postgres():
            stmt = stmt.with_for_update()
        return self.db.execute(stmt).scalar_one_or_none()

    @staticmethod
    def _normalize_requirement_key(
        requirement_text: str,
        requirement_type: RequirementType,
        source_type: RequirementSourceType,
    ) -> tuple[str, RequirementType, RequirementSourceType]:
        normalized_text = " ".join(requirement_text.strip().lower().split())
        return (normalized_text, requirement_type, source_type)

    def confirm_requirements(
        self,
        user: User,
        target_id: uuid.UUID,
        payload: RoleRequirementBulkConfirmRequest,
    ) -> RoleRequirementBulkConfirmResponse:
        """
        Atomically confirm and persist candidate-reviewed role requirements for a target.
        - Validates target ownership (404 if missing/unowned).
        - Consolidates exact logical duplicates within the batch; rejects conflicting
          non-null skill_ids inside the batch (422).
        - Batch-validates all explicit skill_ids against the canonical Skill catalog (422).
        - Locks the parent CandidateTarget row (FOR UPDATE on PostgreSQL) to serialize
          concurrent confirmations for the same target.
        - Idempotently reuses existing equivalent requirements and raises 409 on
          conflicting skill mappings against existing rows.
        """
        target = self._get_validated_target(user, target_id)

        # 1. Consolidate batch duplicates & detect intra-batch conflicts
        deduped_batch: dict[
            tuple[str, RequirementType, RequirementSourceType],
            RoleRequirementConfirmItem,
        ] = {}
        for item in payload.requirements:
            key = self._normalize_requirement_key(
                item.requirement_text,
                item.requirement_type,
                RequirementSourceType.JOB_DESCRIPTION,
            )
            prev = deduped_batch.get(key)
            if prev is None:
                deduped_batch[key] = item
                continue
            if prev.importance != item.importance:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="Conflicting importance values specified for duplicate requirement in batch.",
                )
            if (
                prev.skill_id is not None
                and item.skill_id is not None
                and prev.skill_id != item.skill_id
            ):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="Conflicting skill mappings specified for duplicate requirement in batch.",
                )
            if prev.skill_id is None and item.skill_id is not None:
                deduped_batch[key] = prev.model_copy(update={"skill_id": item.skill_id})

        # 2. Batch-validate all explicit skill IDs in a single query
        requested_skill_ids = [
            item.skill_id
            for item in deduped_batch.values()
            if item.skill_id is not None
        ]
        if requested_skill_ids:
            found_skills = self.skill_repo.get_by_ids(requested_skill_ids)
            found_ids = {s.id for s in found_skills}
            missing_ids = [
                str(sid)
                for sid in dict.fromkeys(requested_skill_ids)
                if sid not in found_ids
            ]
            if missing_ids:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Unknown canonical skill IDs: {', '.join(missing_ids)}",
                )

        # 3. Lock target row, check existing requirements, and insert atomically
        locked_target = self._lock_target(target.id)
        if locked_target is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Candidate target not found.",
            )

        existing_reqs = self.requirement_repo.list_by_target(locked_target.id)
        existing_groups: dict[
            tuple[str, RequirementType, RequirementSourceType], list[RoleRequirement]
        ] = {}
        for req in sorted(existing_reqs, key=lambda r: (r.created_at, str(r.id))):
            ekey = self._normalize_requirement_key(
                req.requirement_text, req.requirement_type, req.source_type
            )
            existing_groups.setdefault(ekey, []).append(req)

        to_create: list[RoleRequirement] = []
        ordered_results: list[RoleRequirement] = []
        reused_count = 0

        try:
            for key, item in deduped_batch.items():
                matches = existing_groups.get(key)
                if matches:
                    if (
                        len({m.importance for m in matches}) > 1
                        or len({m.skill_id for m in matches}) > 1
                    ):
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail="Multiple conflicting existing requirements match this requirement.",
                        )
                    existing = matches[0]
                    if existing.importance != item.importance:
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail="Requirement already exists with a different importance.",
                        )
                    if existing.skill_id is None and item.skill_id is not None:
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail="Requirement already exists without a skill mapping and cannot be overwritten.",
                        )
                    if (
                        existing.skill_id is not None
                        and item.skill_id is not None
                        and existing.skill_id != item.skill_id
                    ):
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail="Requirement already exists with a conflicting skill mapping.",
                        )
                    reused_count += 1
                    ordered_results.append(existing)
                    continue

                new_req = RoleRequirement(
                    candidate_target_id=locked_target.id,
                    skill_id=item.skill_id,
                    requirement_text=item.requirement_text,
                    requirement_type=item.requirement_type,
                    importance=item.importance,
                    source_type=RequirementSourceType.JOB_DESCRIPTION,
                )
                self.db.add(new_req)
                to_create.append(new_req)
                ordered_results.append(new_req)

            if to_create:
                self.db.commit()
                for req in to_create:
                    self.db.refresh(req)
            elif self._is_postgres():
                self.db.commit()
        except HTTPException:
            self.db.rollback()
            raise
        except IntegrityError:
            self.db.rollback()
            raise

        return RoleRequirementBulkConfirmResponse(
            candidate_target_id=locked_target.id,
            created_count=len(to_create),
            reused_count=reused_count,
            requirements=[
                RoleRequirementResponse.model_validate(r) for r in ordered_results
            ],
        )
