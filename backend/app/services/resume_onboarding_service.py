"""Service for candidate-confirmed resume onboarding workflows."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.candidate_claim import CandidateClaim, ClaimOrigin, ClaimType
from app.models.candidate_skill import CandidateSkill, CandidateSkillEvidence
from app.models.resume_parse import ParseStatus, ResumeParse
from app.models.user import User
from app.repositories.candidate_claim import CandidateClaimRepository
from app.repositories.candidate_skill import CandidateSkillRepository
from app.repositories.resume import ResumeRepository
from app.repositories.resume_parse import ResumeParseRepository
from app.repositories.skill import SkillRepository
from app.schemas.candidate_claim import CandidateClaimResponse
from app.schemas.candidate_skill import CandidateSkillResponse
from app.schemas.resume_onboarding import (
    ResumeOnboardingConfirmItem,
    ResumeOnboardingConfirmRequest,
    ResumeOnboardingConfirmResponse,
    ResumeOnboardingPreviewItem,
    ResumeOnboardingPreviewResponse,
    SkillMappingStatus,
)
from app.services.skill_service import SkillBatchResolution, SkillService
from app.utils.json_pointer import resolve_json_pointer
from app.utils.skill_normalization import normalize_skill_name

_SUPPORTED_ONBOARDING_CLAIM_TYPES = frozenset(
    {
        ClaimType.SKILL,
        ClaimType.PROJECT,
        ClaimType.EXPERIENCE,
        ClaimType.EDUCATION,
        ClaimType.CERTIFICATION,
    }
)

_SKILL_STATUS_MAP: dict[str, SkillMappingStatus] = {
    "MATCHED": SkillMappingStatus.MATCHED,
    "UNMAPPED": SkillMappingStatus.UNMAPPED,
    "AMBIGUOUS": SkillMappingStatus.AMBIGUOUS,
}


def normalize_claim_text(value: str) -> str:
    """Collapse internal whitespace runs and strip leading/trailing whitespace."""
    return " ".join(value.split())


def _clean_text(value: Any) -> str | None:
    """Return a whitespace-normalized non-empty string if value is a str, else None."""
    if not isinstance(value, str):
        return None
    cleaned = normalize_claim_text(value)
    return cleaned if cleaned else None


def _clean_string_list(value: Any) -> list[str]:
    """Extract non-empty normalized strings from a list, ignoring invalid items."""
    if not isinstance(value, list):
        return []
    cleaned_items: list[str] = []
    for item in value:
        cleaned = _clean_text(item)
        if cleaned is not None:
            cleaned_items.append(cleaned)
    return cleaned_items


def _escape_pointer_token(token: str | int) -> str:
    """Escape a single RFC 6901 JSON Pointer reference token."""
    return str(token).replace("~", "~0").replace("/", "~1")


def _build_pointer(*tokens: str | int) -> str:
    """Build an RFC 6901 JSON Pointer from path tokens."""
    return "/" + "/".join(_escape_pointer_token(t) for t in tokens)


def build_canonical_claim_text(
    claim_type: ClaimType, resolved_value: Any
) -> str | None:
    """
    Deterministically build the canonical claim text from a JSON-pointer-resolved
    canonical resume value.

    Shared by both onboarding preview (Step 3.3b) and onboarding confirmation
    verification (Step 3.3c) so both paths produce identical claim text for a
    given `(claim_type, canonical_path)` in a pinned `ResumeParse`.
    """
    if claim_type == ClaimType.SKILL:
        return _clean_text(resolved_value)

    if not isinstance(resolved_value, dict):
        return None

    if claim_type == ClaimType.PROJECT:
        name = _clean_text(resolved_value.get("name"))
        tech_parts = _clean_string_list(resolved_value.get("technologies"))
        desc_parts = _clean_string_list(resolved_value.get("description"))

        summary_parts: list[str] = []
        if name:
            summary_parts.append(name)
        if tech_parts:
            summary_parts.append(f"Technologies: {', '.join(tech_parts)}")
        if desc_parts:
            summary_parts.append("; ".join(desc_parts))
        return " — ".join(summary_parts) if summary_parts else None

    if claim_type == ClaimType.EXPERIENCE:
        role = _clean_text(resolved_value.get("role"))
        organization = _clean_text(resolved_value.get("organization"))
        location = _clean_text(resolved_value.get("location"))
        desc_parts = _clean_string_list(resolved_value.get("description"))

        header_parts: list[str] = []
        if role and organization:
            header_parts.append(f"{role} at {organization}")
        elif role:
            header_parts.append(role)
        elif organization:
            header_parts.append(organization)
        if location:
            header_parts.append(f"({location})")

        header = " ".join(header_parts)
        summary_parts = []
        if header:
            summary_parts.append(header)
        if desc_parts:
            summary_parts.append("; ".join(desc_parts))
        return " — ".join(summary_parts) if summary_parts else None

    if claim_type == ClaimType.EDUCATION:
        degree = _clean_text(resolved_value.get("degree"))
        field_of_study = _clean_text(resolved_value.get("field_of_study"))
        institution = _clean_text(resolved_value.get("institution"))

        degree_part = ""
        if degree and field_of_study:
            degree_part = f"{degree} in {field_of_study}"
        elif degree:
            degree_part = degree
        elif field_of_study:
            degree_part = field_of_study

        parts: list[str] = []
        if degree_part:
            parts.append(degree_part)
        if institution:
            parts.append(f"at {institution}" if degree_part else institution)
        return " ".join(parts) if parts else None

    if claim_type == ClaimType.CERTIFICATION:
        name = _clean_text(resolved_value.get("name"))
        issuer = _clean_text(resolved_value.get("issuer"))
        credential_id = _clean_text(resolved_value.get("credential_id"))

        if not name and not issuer:
            return None

        parts = []
        if name and issuer:
            parts.append(f"{name} ({issuer})")
        elif name:
            parts.append(name)
        elif issuer:
            parts.append(issuer)
        if credential_id:
            parts.append(f"[ID: {credential_id}]")
        return " ".join(parts)

    return None


class ResumeOnboardingService:
    """Read-only preview and candidate-confirmed onboarding from resume parses."""

    def __init__(self, db: Session) -> None:
        self.db = db
        self.resume_repo = ResumeRepository(db)
        self.parse_repo = ResumeParseRepository(db)
        self.claim_repo = CandidateClaimRepository(db)
        self.candidate_skill_repo = CandidateSkillRepository(db)
        self.skill_repo = SkillRepository(db)
        self.skill_service = SkillService(db)

    def preview_onboarding(
        self,
        user: User,
        resume_id: uuid.UUID,
        *,
        parse_id: uuid.UUID | None = None,
    ) -> ResumeOnboardingPreviewResponse:
        """Build a read-only onboarding preview of claim proposals from a READY parse."""
        resume = self.resume_repo.get_user_resume(resume_id, user.id)
        if resume is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Resume not found.",
            )

        parse = self._resolve_target_parse(user.id, resume.id, parse_id=parse_id)
        canonical_data = parse.canonical_data
        if not isinstance(canonical_data, dict):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Resume parse does not contain usable canonical data.",
            )

        existing_claims = self.claim_repo.list_by_user_and_parse(user.id, parse.id)
        existing_by_key: dict[tuple[str, ClaimType], uuid.UUID] = {}
        for claim in existing_claims:
            if claim.canonical_path is not None:
                existing_by_key.setdefault(
                    (claim.canonical_path, claim.claim_type), claim.id
                )

        items: list[ResumeOnboardingPreviewItem] = []
        self._extract_skills(canonical_data, existing_by_key, items)
        self._extract_object_section(
            canonical_data=canonical_data,
            section_key="projects",
            claim_type=ClaimType.PROJECT,
            existing_by_key=existing_by_key,
            items=items,
        )
        self._extract_object_section(
            canonical_data=canonical_data,
            section_key="experience",
            claim_type=ClaimType.EXPERIENCE,
            existing_by_key=existing_by_key,
            items=items,
        )
        self._extract_object_section(
            canonical_data=canonical_data,
            section_key="education",
            claim_type=ClaimType.EDUCATION,
            existing_by_key=existing_by_key,
            items=items,
        )
        self._extract_object_section(
            canonical_data=canonical_data,
            section_key="certifications",
            claim_type=ClaimType.CERTIFICATION,
            existing_by_key=existing_by_key,
            items=items,
        )

        return ResumeOnboardingPreviewResponse(
            resume_id=resume.id,
            resume_parse_id=parse.id,
            resume_version=parse.resume_version,
            parser_version=parse.parser_version,
            schema_version=parse.schema_version,
            items=items,
            total_items=len(items),
        )

    def confirm_onboarding(
        self,
        user: User,
        resume_id: uuid.UUID,
        payload: ResumeOnboardingConfirmRequest,
    ) -> ResumeOnboardingConfirmResponse:
        """
        Atomically materialize candidate-confirmed resume claims and explicit
        skill provenance associations from a pinned READY ResumeParse.
        """
        resume = self.resume_repo.get_user_resume(resume_id, user.id)
        if resume is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Resume not found.",
            )

        parse = self._resolve_target_parse(
            user.id, resume.id, parse_id=payload.resume_parse_id
        )
        canonical_data = parse.canonical_data
        if not isinstance(canonical_data, dict):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Resume parse does not contain usable canonical data.",
            )

        consolidated = self._validate_and_consolidate_confirm_items(
            canonical_data, payload.claims
        )
        self._validate_explicit_skills(consolidated)

        try:
            self._lock_user(user.id)
            with self.db.begin_nested():
                (
                    claims,
                    skills,
                    created_claims,
                    reused_claims,
                    created_skills,
                    reused_skills,
                    created_evidence,
                ) = self._apply_confirmation_atomically(user.id, parse.id, consolidated)
            self.db.commit()
        except HTTPException:
            raise
        except IntegrityError as exc:
            self.db.rollback()
            if self._is_known_uniqueness_conflict(exc):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Concurrent confirmation conflicted with an existing claim or skill.",
                ) from exc
            raise

        for claim in claims:
            self.db.refresh(claim)

        skill_ids = [cs.skill_id for cs in skills]
        refreshed_skills = (
            list(
                self.candidate_skill_repo.get_by_user_and_skill_ids(user.id, skill_ids)
            )
            if skill_ids
            else []
        )
        refreshed_by_id = {cs.id: cs for cs in refreshed_skills}
        ordered_skills = [
            refreshed_by_id[cs.id] for cs in skills if cs.id in refreshed_by_id
        ]

        return ResumeOnboardingConfirmResponse(
            resume_id=resume.id,
            resume_parse_id=parse.id,
            created_claims_count=created_claims,
            reused_claims_count=reused_claims,
            created_skills_count=created_skills,
            reused_skills_count=reused_skills,
            created_skill_evidence_count=created_evidence,
            claims=[CandidateClaimResponse.model_validate(c) for c in claims],
            skills=[CandidateSkillResponse.model_validate(cs) for cs in ordered_skills],
        )

    def _validate_and_consolidate_confirm_items(
        self,
        canonical_data: dict[str, Any],
        submitted: list[ResumeOnboardingConfirmItem],
    ) -> list[tuple[ResumeOnboardingConfirmItem, str]]:
        """Validate pointers/texts against canonical_data and deduplicate batch."""
        deduped: dict[
            tuple[str, ClaimType], tuple[ResumeOnboardingConfirmItem, str]
        ] = {}

        for item in submitted:
            if item.claim_type not in _SUPPORTED_ONBOARDING_CLAIM_TYPES:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Unsupported onboarding claim type '{item.claim_type}'.",
                )
            if item.skill_id is not None and item.claim_type != ClaimType.SKILL:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="skill_id is only allowed when claim_type is SKILL.",
                )

            try:
                resolved = resolve_json_pointer(canonical_data, item.canonical_path)
            except (KeyError, IndexError, TypeError, ValueError) as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=(
                        f"canonical_path '{item.canonical_path}' does not resolve in "
                        "the pinned resume parse."
                    ),
                ) from exc
            if resolved is None:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=(
                        f"canonical_path '{item.canonical_path}' does not resolve in "
                        "the pinned resume parse."
                    ),
                )

            canonical_text = build_canonical_claim_text(item.claim_type, resolved)
            if canonical_text is None:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=(
                        f"canonical_path '{item.canonical_path}' does not represent "
                        "a valid extractable claim."
                    ),
                )

            if normalize_claim_text(item.claim_text) != canonical_text:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=(
                        f"Submitted claim_text for '{item.canonical_path}' does not "
                        "match the pinned canonical resume snapshot."
                    ),
                )

            key = (item.canonical_path, item.claim_type)
            prev_entry = deduped.get(key)
            if prev_entry is None:
                deduped[key] = (item, canonical_text)
                continue

            prev_item, _ = prev_entry
            if (
                prev_item.skill_id is not None
                and item.skill_id is not None
                and prev_item.skill_id != item.skill_id
            ):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=(
                        f"Conflicting skill mappings specified for duplicate claim "
                        f"'{item.canonical_path}'."
                    ),
                )
            if prev_item.skill_id is None and item.skill_id is not None:
                deduped[key] = (
                    prev_item.model_copy(update={"skill_id": item.skill_id}),
                    canonical_text,
                )

        return list(deduped.values())

    def _validate_explicit_skills(
        self,
        consolidated: list[tuple[ResumeOnboardingConfirmItem, str]],
    ) -> None:
        """Batch-validate all explicit skill IDs against the canonical Skill catalog."""
        requested_skill_ids = [
            item.skill_id for item, _ in consolidated if item.skill_id is not None
        ]
        if not requested_skill_ids:
            return

        found = self.skill_repo.get_by_ids(requested_skill_ids)
        found_ids = {s.id for s in found}
        missing = [
            str(sid)
            for sid in dict.fromkeys(requested_skill_ids)
            if sid not in found_ids
        ]
        if missing:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Unknown canonical skill IDs: {', '.join(missing)}",
            )

    def _is_postgres(self) -> bool:
        bind = self.db.get_bind()
        return bind is not None and bind.dialect.name == "postgresql"

    def _lock_user(self, user_id: uuid.UUID) -> None:
        stmt = select(User).where(User.id == user_id)
        if self._is_postgres():
            stmt = stmt.with_for_update()
        self.db.execute(stmt).scalar_one_or_none()

    @staticmethod
    def _is_known_uniqueness_conflict(exc: IntegrityError) -> bool:
        orig = exc.orig
        diag = getattr(orig, "diag", None)
        constraint_name = getattr(diag, "constraint_name", None)
        if constraint_name in {
            "uq_candidate_skills_user_skill",
            "uq_candidate_skill_evidence_skill_claim",
        }:
            return True
        msg = str(orig).lower()
        return (
            "uq_candidate_skills_user_skill" in msg
            or "uq_candidate_skill_evidence_skill_claim" in msg
            or "unique constraint failed: candidate_skills.user_id, candidate_skills.skill_id"
            in msg
            or "unique constraint failed: candidate_skill_evidence.candidate_skill_id, candidate_skill_evidence.candidate_claim_id"
            in msg
        )

    def _apply_confirmation_atomically(
        self,
        user_id: uuid.UUID,
        parse_id: uuid.UUID,
        consolidated: list[tuple[ResumeOnboardingConfirmItem, str]],
    ) -> tuple[
        list[CandidateClaim],
        list[CandidateSkill],
        int,
        int,
        int,
        int,
        int,
    ]:
        existing_claims = self.claim_repo.list_by_user_and_parse(user_id, parse_id)
        existing_by_key: dict[tuple[str, ClaimType], list[CandidateClaim]] = {}
        for claim in existing_claims:
            if claim.canonical_path is not None:
                existing_by_key.setdefault(
                    (claim.canonical_path, claim.claim_type), []
                ).append(claim)

        ordered_claims: list[CandidateClaim] = []
        skill_pairs: list[tuple[CandidateClaim, uuid.UUID]] = []
        created_claims_count = 0
        reused_claims_count = 0

        for item, canonical_text in consolidated:
            key = (item.canonical_path, item.claim_type)
            matches = existing_by_key.get(key, [])
            if matches:
                distinct_texts = {normalize_claim_text(m.claim_text) for m in matches}
                if len(distinct_texts) > 1 or canonical_text not in distinct_texts:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=(
                            f"Existing claim at '{item.canonical_path}' conflicts "
                            "with submitted canonical text."
                        ),
                    )
                claim = matches[0]
                reused_claims_count += 1
            else:
                claim = CandidateClaim(
                    user_id=user_id,
                    resume_parse_id=parse_id,
                    claim_type=item.claim_type,
                    claim_text=canonical_text,
                    canonical_path=item.canonical_path,
                    origin=ClaimOrigin.RESUME,
                )
                self.db.add(claim)
                created_claims_count += 1

            ordered_claims.append(claim)
            if item.skill_id is not None:
                skill_pairs.append((claim, item.skill_id))

        self.db.flush()

        # Check existing claim->skill evidence links for conflicts
        reused_claim_ids = [c.id for c, _ in skill_pairs if c.id is not None]
        existing_claim_links: dict[uuid.UUID, set[uuid.UUID]] = {}
        if reused_claim_ids:
            link_rows = self.db.execute(
                select(
                    CandidateSkillEvidence.candidate_claim_id, CandidateSkill.skill_id
                )
                .join(
                    CandidateSkill,
                    CandidateSkillEvidence.candidate_skill_id == CandidateSkill.id,
                )
                .where(CandidateSkillEvidence.candidate_claim_id.in_(reused_claim_ids))
            ).all()
            for claim_id, linked_skill_id in link_rows:
                if claim_id is not None:
                    existing_claim_links.setdefault(claim_id, set()).add(
                        linked_skill_id
                    )

        for claim, target_skill_id in skill_pairs:
            linked_skills = existing_claim_links.get(claim.id, set())
            if linked_skills and any(sid != target_skill_id for sid in linked_skills):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"Claim at '{claim.canonical_path}' is already mapped to a "
                        "different canonical skill."
                    ),
                )

        # Batch-load existing CandidateSkills
        target_skill_ids = [sid for _, sid in skill_pairs]
        existing_cs_list = (
            list(
                self.candidate_skill_repo.get_by_user_and_skill_ids(
                    user_id, target_skill_ids
                )
            )
            if target_skill_ids
            else []
        )
        cs_by_skill_id: dict[uuid.UUID, CandidateSkill] = {
            cs.skill_id: cs for cs in existing_cs_list
        }
        existing_cs_ids = {cs.id for cs in existing_cs_list}

        existing_ev_pairs: set[tuple[uuid.UUID, uuid.UUID]] = set()
        for cs in existing_cs_list:
            for link in cs.evidence_links:
                if link.candidate_claim_id is not None:
                    existing_ev_pairs.add((cs.id, link.candidate_claim_id))

        ordered_skills: list[CandidateSkill] = []
        seen_skill_ids_in_order: set[uuid.UUID] = set()
        created_skills_count = 0
        reused_skills_count = 0
        created_evidence_count = 0

        for claim, target_skill_id in skill_pairs:
            target_cs: CandidateSkill | None = cs_by_skill_id.get(target_skill_id)
            if target_cs is None:
                target_cs = CandidateSkill(user_id=user_id, skill_id=target_skill_id)
                self.db.add(target_cs)
                self.db.flush()
                cs_by_skill_id[target_skill_id] = target_cs
                created_skills_count += 1
            elif (
                target_skill_id not in seen_skill_ids_in_order
                and target_cs.id in existing_cs_ids
            ):
                reused_skills_count += 1

            if target_skill_id not in seen_skill_ids_in_order:
                seen_skill_ids_in_order.add(target_skill_id)
                ordered_skills.append(target_cs)

            ev_key = (target_cs.id, claim.id)
            if ev_key not in existing_ev_pairs:
                ev = CandidateSkillEvidence(
                    candidate_skill_id=target_cs.id,
                    candidate_claim_id=claim.id,
                )
                self.db.add(ev)
                existing_ev_pairs.add(ev_key)
                created_evidence_count += 1

        self.db.flush()
        return (
            ordered_claims,
            ordered_skills,
            created_claims_count,
            reused_claims_count,
            created_skills_count,
            reused_skills_count,
            created_evidence_count,
        )

    def _resolve_target_parse(
        self,
        user_id: uuid.UUID,
        resume_id: uuid.UUID,
        *,
        parse_id: uuid.UUID | None,
    ) -> ResumeParse:
        """Resolve and validate the target READY ResumeParse for preview."""
        if parse_id is not None:
            parse = self.parse_repo.get_owned_by_id(parse_id, user_id)
            if parse is None or parse.resume_id != resume_id:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Resume parse not found.",
                )
            self._ensure_ready_parse(parse)
            return parse

        latest_ready = self.parse_repo.get_latest_successful_parse(resume_id)
        if latest_ready is not None:
            return latest_ready

        parses = list(self.parse_repo.list_by_resume(resume_id))
        if not parses:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No resume parse found for this resume.",
            )

        if any(p.status == ParseStatus.PROCESSING for p in parses):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Resume parsing is currently in progress.",
            )

        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="No ready resume parse is available; latest parse failed.",
        )

    @staticmethod
    def _ensure_ready_parse(parse: ResumeParse) -> None:
        """Ensure an explicitly requested parse is in READY state."""
        if parse.status == ParseStatus.READY:
            return
        if parse.status == ParseStatus.PROCESSING:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Resume parsing is currently in progress.",
            )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Requested resume parse failed and cannot be previewed.",
        )

    def _extract_skills(
        self,
        canonical_data: dict[str, Any],
        existing_by_key: dict[tuple[str, ClaimType], uuid.UUID],
        items: list[ResumeOnboardingPreviewItem],
    ) -> None:
        skills_section = canonical_data.get("skills")
        if not isinstance(skills_section, list):
            return

        pending_skills: list[tuple[str, str]] = []
        for cat_idx, category_entry in enumerate(skills_section):
            if not isinstance(category_entry, dict):
                continue
            skill_list = category_entry.get("skills")
            if not isinstance(skill_list, list):
                continue
            for skill_idx, raw_skill in enumerate(skill_list):
                skill_name = build_canonical_claim_text(ClaimType.SKILL, raw_skill)
                if skill_name is None:
                    continue
                canonical_path = _build_pointer("skills", cat_idx, "skills", skill_idx)
                pending_skills.append((canonical_path, skill_name))

        if not pending_skills:
            return

        resolutions: dict[str, SkillBatchResolution] = (
            self.skill_service.resolve_skills_batch(
                skill_name for _, skill_name in pending_skills
            )
        )

        for canonical_path, skill_name in pending_skills:
            norm = normalize_skill_name(skill_name)
            resolution = resolutions.get(norm)
            if resolution is not None:
                mapping_status = _SKILL_STATUS_MAP[resolution.status]
                suggested_id = resolution.skill.id if resolution.skill else None
                suggested_name = (
                    resolution.skill.canonical_name if resolution.skill else None
                )
            else:
                mapping_status = SkillMappingStatus.UNMAPPED
                suggested_id = None
                suggested_name = None

            existing_id = existing_by_key.get((canonical_path, ClaimType.SKILL))
            items.append(
                ResumeOnboardingPreviewItem(
                    canonical_path=canonical_path,
                    claim_type=ClaimType.SKILL,
                    claim_text=skill_name,
                    suggested_skill_id=suggested_id,
                    suggested_skill_name=suggested_name,
                    mapping_status=mapping_status,
                    already_confirmed=existing_id is not None,
                    existing_claim_id=existing_id,
                )
            )

    @staticmethod
    def _extract_object_section(
        *,
        canonical_data: dict[str, Any],
        section_key: str,
        claim_type: ClaimType,
        existing_by_key: dict[tuple[str, ClaimType], uuid.UUID],
        items: list[ResumeOnboardingPreviewItem],
    ) -> None:
        entries = canonical_data.get(section_key)
        if not isinstance(entries, list):
            return

        for idx, entry in enumerate(entries):
            claim_text = build_canonical_claim_text(claim_type, entry)
            if claim_text is None:
                continue
            canonical_path = _build_pointer(section_key, idx)
            existing_id = existing_by_key.get((canonical_path, claim_type))
            items.append(
                ResumeOnboardingPreviewItem(
                    canonical_path=canonical_path,
                    claim_type=claim_type,
                    claim_text=claim_text,
                    suggested_skill_id=None,
                    suggested_skill_name=None,
                    mapping_status=SkillMappingStatus.NOT_APPLICABLE,
                    already_confirmed=existing_id is not None,
                    existing_claim_id=existing_id,
                )
            )
