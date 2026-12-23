import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.assessment_definition import (
    AssessmentDefinition,
    AssessmentDifficulty,
    AssessmentStatus,
    AssessmentType,
)
from app.models.assessment_task import AssessmentTask, TaskType
from app.models.candidate_claim import CandidateClaim, ClaimOrigin, ClaimType
from app.models.candidate_profile import CandidateProfile
from app.models.candidate_skill import CandidateSkill, CandidateSkillEvidence
from app.models.candidate_target import CandidateTarget
from app.models.competency import Competency, CompetencyDimension
from app.models.evaluation_rubric import EvaluationMode, EvaluationRubric
from app.models.evidence_item import EvidenceItem, EvidenceType
from app.models.evidence_source import (
    AccessMode,
    EvidenceSource,
    EvidenceSourceStatus,
    EvidenceSourceType,
)
from app.models.resume import Resume, ResumeStatus
from app.models.resume_parse import ParseStatus, ResumeParse
from app.models.role_requirement import (
    RequirementImportance,
    RequirementSourceType,
    RequirementType,
    RoleRequirement,
)
from app.models.skill import Skill
from app.models.user import User
from app.models.verification_result import (
    VerificationEvidence,
    VerificationOutcome,
    VerificationResult,
    VerificationType,
)
from app.schemas.recommendation import (
    CatalogCoverageStatus,
    CompletionCriteriaType,
    GapCategory,
    RecommendationActionType,
    RecommendationPriorityTier,
)
from app.services.recommendation_service import RecommendationService


def _create_user(db: Session, prefix: str = "rec_user") -> User:
    uid = uuid.uuid4().hex[:8]
    user = User(
        email=f"{prefix}_{uid}@nextround.in",
        hashed_password="hashed_pw_test",
        name=f"Rec User {uid}",
        is_active=True,
    )
    db.add(user)
    db.flush()
    return user


def _create_profile_and_target(
    db: Session, user: User, role_title: str = "Backend Engineer"
) -> tuple[CandidateProfile, CandidateTarget]:
    profile = CandidateProfile(user_id=user.id, graduation_year=2025)
    db.add(profile)
    db.flush()
    target = CandidateTarget(
        candidate_profile_id=profile.id,
        role_title=role_title,
        company="NextRound",
        is_active=True,
    )
    db.add(target)
    db.flush()
    return profile, target


def _create_skill(db: Session, name: str) -> Skill:
    skill = Skill(
        canonical_name=f"{name}-{uuid.uuid4().hex[:4]}",
        category="Engineering",
        aliases=[],
    )
    db.add(skill)
    db.flush()
    return skill


def _create_published_assessment(
    db: Session,
    *,
    identifier: str,
    title: str,
    skill: Skill,
    dimension: CompetencyDimension,
    version: int = 1,
    status_val: AssessmentStatus = AssessmentStatus.PUBLISHED,
    secret_answer: str = "SECRET_ANSWER_KEY_DO_NOT_LEAK",
) -> AssessmentDefinition:
    defn = AssessmentDefinition(
        identifier=identifier,
        version=version,
        title=title,
        description="Assessment description",
        assessment_type=AssessmentType.CONCEPTUAL_KNOWLEDGE,
        difficulty=AssessmentDifficulty.INTERMEDIATE,
        duration_minutes=30,
        status=status_val,
    )
    db.add(defn)
    db.flush()

    comp = Competency(
        identifier=f"comp-{identifier}-v{version}-{uuid.uuid4().hex[:4]}",
        name=f"Comp {title}",
        description="Competency description",
        dimension=dimension,
        skill_id=skill.id,
    )
    db.add(comp)
    db.flush()

    task = AssessmentTask(
        assessment_definition_id=defn.id,
        competency_id=comp.id,
        identifier=f"task-{uuid.uuid4().hex[:6]}",
        order_index=0,
        task_type=TaskType.MULTIPLE_CHOICE,
        title="Task 1",
        prompt="Prompt 1",
        payload={"choices": [{"id": "a", "text": "Option A"}]},
        task_metadata={},
    )
    db.add(task)
    db.flush()

    rubric = EvaluationRubric(
        task_id=task.id,
        evaluation_mode=EvaluationMode.AUTOMATED,
        criteria=[{"criterion_id": "c1", "name": "C1", "description": "Secret"}],
        rubric_metadata={"correct_option_ids": ["a"], "secret": secret_answer},
    )
    db.add(rubric)
    db.flush()
    return defn


def _link_verified_skill_evidence(
    db: Session,
    *,
    user: User,
    skill: Skill,
    outcome: VerificationOutcome,
    verification_type: VerificationType = VerificationType.ASSESSMENT,
    access_status: EvidenceSourceStatus = EvidenceSourceStatus.AVAILABLE,
    source_type: EvidenceSourceType = EvidenceSourceType.ASSESSMENT,
) -> tuple[CandidateSkill, EvidenceSource, EvidenceItem, VerificationResult]:
    src = EvidenceSource(
        user_id=user.id,
        source_type=source_type,
        source_uri=f"nextround://assessments/attempts/{uuid.uuid4()}",
        access_mode=(
            AccessMode.INTERNAL
            if source_type == EvidenceSourceType.ASSESSMENT
            else AccessMode.PUBLIC
        ),
        access_status=access_status,
        last_checked_at=datetime.now(UTC),
    )
    db.add(src)
    db.flush()

    item = EvidenceItem(
        evidence_source_id=src.id,
        evidence_type=(
            EvidenceType.ASSESSMENT_RESULT
            if source_type == EvidenceSourceType.ASSESSMENT
            else EvidenceType.REPOSITORY_METADATA
        ),
        description="Observed skill evidence",
        observed_at=datetime.now(UTC),
    )
    db.add(item)
    db.flush()

    claim: CandidateClaim | None = None
    if verification_type == VerificationType.CLAIM_SUPPORT:
        claim = CandidateClaim(
            user_id=user.id,
            claim_type=ClaimType.SKILL,
            claim_text=f"Claim for {skill.canonical_name}",
            origin=ClaimOrigin.USER_DECLARED,
        )
        db.add(claim)
        db.flush()

    vr = VerificationResult(
        candidate_claim_id=claim.id if claim else None,
        evidence_source_id=src.id,
        verification_type=verification_type,
        outcome=outcome,
        method_version="test-v1",
        explanation="Verification explanation",
        checked_at=datetime.now(UTC),
    )
    db.add(vr)
    db.flush()
    db.add(VerificationEvidence(verification_result_id=vr.id, evidence_item_id=item.id))

    cs = (
        db.query(CandidateSkill)
        .filter_by(user_id=user.id, skill_id=skill.id)
        .one_or_none()
    )
    if cs is None:
        cs = CandidateSkill(user_id=user.id, skill_id=skill.id)
        db.add(cs)
        db.flush()
    if claim is not None:
        db.add(
            CandidateSkillEvidence(
                candidate_skill_id=cs.id, candidate_claim_id=claim.id
            )
        )
    db.add(CandidateSkillEvidence(candidate_skill_id=cs.id, evidence_item_id=item.id))
    db.flush()
    return cs, src, item, vr


def test_missing_evidence_never_classified_as_knowledge_or_experience_gap(
    db: Session,
) -> None:
    """Absent claims/evidence on SKILL or EXPERIENCE must become EVIDENCE_GAP, never KNOWLEDGE_GAP or PRACTICAL_EXPERIENCE_GAP."""
    user = _create_user(db)
    _, target = _create_profile_and_target(db, user)
    skill_py = _create_skill(db, "Python")
    skill_k8s = _create_skill(db, "Kubernetes")

    _create_published_assessment(
        db,
        identifier="py-knowledge",
        title="Python Fundamentals",
        skill=skill_py,
        dimension=CompetencyDimension.KNOWLEDGE,
    )

    req_skill = RoleRequirement(
        candidate_target_id=target.id,
        skill_id=skill_py.id,
        requirement_text="Python backend programming",
        requirement_type=RequirementType.SKILL,
        importance=RequirementImportance.REQUIRED,
        source_type=RequirementSourceType.JOB_DESCRIPTION,
    )
    req_exp = RoleRequirement(
        candidate_target_id=target.id,
        skill_id=skill_k8s.id,
        requirement_text="2+ years operating Kubernetes clusters",
        requirement_type=RequirementType.EXPERIENCE,
        importance=RequirementImportance.PREFERRED,
        source_type=RequirementSourceType.JOB_DESCRIPTION,
    )
    db.add_all([req_skill, req_exp])
    db.commit()

    report = RecommendationService(db).get_target_recommendations(user, target.id)
    assert report.total_recommendations == 2

    by_req = {r.provenance.requirement_id: r for r in report.recommendations}
    rec_py = by_req[req_skill.id]
    assert rec_py.gap_category == GapCategory.EVIDENCE_GAP
    assert rec_py.action.action_type == RecommendationActionType.COMPLETE_ASSESSMENT
    assert (
        rec_py.action.catalog_coverage
        == CatalogCoverageStatus.PUBLISHED_ASSESSMENT_AVAILABLE
    )
    assert (
        rec_py.completion_criteria.criteria_type
        == CompletionCriteriaType.ASSESSMENT_EVALUATED_SUPPORTED
    )
    assert "not broad skill mastery" in rec_py.action.rationale.lower()

    rec_k8s = by_req[req_exp.id]
    assert rec_k8s.gap_category == GapCategory.EVIDENCE_GAP
    assert (
        rec_k8s.action.action_type == RecommendationActionType.DOCUMENT_IMPLEMENTATION
    )
    assert (
        rec_k8s.action.catalog_coverage
        == CatalogCoverageStatus.NO_SUITABLE_PUBLISHED_ASSESSMENT
    )


def test_classification_matrix_knowledge_eligibility_experience_and_unmapped(
    db: Session,
) -> None:
    """Verifies KNOWLEDGE_GAP, ELIGIBILITY_GAP (mandatory vs optional), PRACTICAL_EXPERIENCE_GAP, and UNMAPPED_REQUIREMENT."""
    user = _create_user(db)
    _, target = _create_profile_and_target(db, user)
    sk_know = _create_skill(db, "Algorithms")
    sk_elig_req = _create_skill(db, "AWS-Cert-Req")
    sk_elig_opt = _create_skill(db, "AWS-Cert-Opt")
    sk_exp = _create_skill(db, "Distributed-Exp")

    _link_verified_skill_evidence(
        db,
        user=user,
        skill=sk_know,
        outcome=VerificationOutcome.CONTRADICTED,
        verification_type=VerificationType.ASSESSMENT,
    )
    _link_verified_skill_evidence(
        db,
        user=user,
        skill=sk_elig_req,
        outcome=VerificationOutcome.CONTRADICTED,
        verification_type=VerificationType.CLAIM_SUPPORT,
        source_type=EvidenceSourceType.OTHER,
    )
    _link_verified_skill_evidence(
        db,
        user=user,
        skill=sk_exp,
        outcome=VerificationOutcome.CONTRADICTED,
        verification_type=VerificationType.CLAIM_SUPPORT,
        source_type=EvidenceSourceType.GITHUB_REPOSITORY,
    )

    r_know = RoleRequirement(
        candidate_target_id=target.id,
        skill_id=sk_know.id,
        requirement_text="Algorithmic problem solving",
        requirement_type=RequirementType.SKILL,
        importance=RequirementImportance.REQUIRED,
        source_type=RequirementSourceType.JOB_DESCRIPTION,
    )
    r_elig_req = RoleRequirement(
        candidate_target_id=target.id,
        skill_id=sk_elig_req.id,
        requirement_text="Required AWS Certification",
        requirement_type=RequirementType.QUALIFICATION,
        importance=RequirementImportance.REQUIRED,
        source_type=RequirementSourceType.JOB_DESCRIPTION,
    )
    r_elig_opt = RoleRequirement(
        candidate_target_id=target.id,
        skill_id=sk_elig_opt.id,
        requirement_text="Preferred Cloud Certification",
        requirement_type=RequirementType.QUALIFICATION,
        importance=RequirementImportance.PREFERRED,
        source_type=RequirementSourceType.JOB_DESCRIPTION,
    )
    r_exp = RoleRequirement(
        candidate_target_id=target.id,
        skill_id=sk_exp.id,
        requirement_text="Distributed systems production experience",
        requirement_type=RequirementType.EXPERIENCE,
        importance=RequirementImportance.REQUIRED,
        source_type=RequirementSourceType.JOB_DESCRIPTION,
    )
    r_unmapped = RoleRequirement(
        candidate_target_id=target.id,
        skill_id=None,
        requirement_text="Strong cross-functional communication",
        requirement_type=RequirementType.OTHER,
        importance=RequirementImportance.UNSPECIFIED,
        source_type=RequirementSourceType.JOB_DESCRIPTION,
    )
    db.add_all([r_know, r_elig_req, r_elig_opt, r_exp, r_unmapped])
    db.commit()

    report = RecommendationService(db).get_target_recommendations(user, target.id)
    by_req = {r.provenance.requirement_id: r for r in report.recommendations}

    assert by_req[r_know.id].gap_category == GapCategory.KNOWLEDGE_GAP
    assert by_req[r_elig_req.id].gap_category == GapCategory.ELIGIBILITY_GAP
    # Missing/unverified optional qualification must NOT be ELIGIBILITY_GAP
    assert by_req[r_elig_opt.id].gap_category == GapCategory.EVIDENCE_GAP
    assert (
        by_req[r_elig_opt.id].action.action_type
        == RecommendationActionType.UPLOAD_QUALIFICATION_PROOF
    )
    assert by_req[r_exp.id].gap_category == GapCategory.PRACTICAL_EXPERIENCE_GAP

    unmapped = by_req[r_unmapped.id]
    assert unmapped.gap_category == GapCategory.UNMAPPED_REQUIREMENT
    assert unmapped.priority_tier == RecommendationPriorityTier.LOW
    assert unmapped.provenance.skill_id is None
    assert (
        unmapped.provenance.requirement_text == "Strong cross-functional communication"
    )


def test_resume_gap_requires_ready_parse_and_suppresses_when_incomplete(
    db: Session,
) -> None:
    """RESUME_GAP only triggers when a READY ResumeParse exists and lacks a RESUME-origin claim."""
    user = _create_user(db)
    _, target = _create_profile_and_target(db, user)
    sk_py = _create_skill(db, "Python-Res")
    sk_sql = _create_skill(db, "SQL-Res")

    cs_py, _, _, _ = _link_verified_skill_evidence(
        db,
        user=user,
        skill=sk_py,
        outcome=VerificationOutcome.SUPPORTED,
    )
    cs_sql, _, _, _ = _link_verified_skill_evidence(
        db,
        user=user,
        skill=sk_sql,
        outcome=VerificationOutcome.SUPPORTED,
    )

    r_py = RoleRequirement(
        candidate_target_id=target.id,
        skill_id=sk_py.id,
        requirement_text="Python",
        requirement_type=RequirementType.SKILL,
        importance=RequirementImportance.REQUIRED,
        source_type=RequirementSourceType.JOB_DESCRIPTION,
    )
    r_sql = RoleRequirement(
        candidate_target_id=target.id,
        skill_id=sk_sql.id,
        requirement_text="SQL",
        requirement_type=RequirementType.SKILL,
        importance=RequirementImportance.REQUIRED,
        source_type=RequirementSourceType.JOB_DESCRIPTION,
    )
    db.add_all([r_py, r_sql])
    db.flush()

    # 1. Resume uploaded but parse is PROCESSING -> suppresses RESUME_GAP
    resume = Resume(
        user_id=user.id,
        version=1,
        original_filename="cv.pdf",
        storage_key=f"resumes/{user.id}/cv.pdf",
        mime_type="application/pdf",
        file_size=1024,
        status=ResumeStatus.UPLOADED,
    )
    db.add(resume)
    db.flush()
    parse_proc = ResumeParse(
        resume_id=resume.id,
        resume_version=1,
        parser_version="v1",
        schema_version="v1",
        status=ParseStatus.PROCESSING,
    )
    db.add(parse_proc)
    db.commit()

    rep_proc = RecommendationService(db).get_target_recommendations(user, target.id)
    assert all(
        r.gap_category != GapCategory.RESUME_GAP for r in rep_proc.recommendations
    )
    assert all(
        r.action.action_type == RecommendationActionType.AWAIT_RESUME_PARSE
        and r.action.is_waiting_state is True
        for r in rep_proc.recommendations
    )

    # 2. READY parse exists; Python has linked RESUME claim, SQL does not -> SQL is RESUME_GAP, Python is satisfied
    parse_ready = ResumeParse(
        resume_id=resume.id,
        resume_version=1,
        parser_version="v1",
        schema_version="v1",
        status=ParseStatus.READY,
        canonical_data={"skills": ["Python"]},
        created_at=datetime.now(UTC) + timedelta(seconds=1),
    )
    db.add(parse_ready)
    db.flush()
    claim_py = CandidateClaim(
        user_id=user.id,
        resume_parse_id=parse_ready.id,
        claim_type=ClaimType.SKILL,
        claim_text="Python",
        canonical_path="skills[0]",
        origin=ClaimOrigin.RESUME,
    )
    db.add(claim_py)
    db.flush()
    db.add(
        CandidateSkillEvidence(
            candidate_skill_id=cs_py.id, candidate_claim_id=claim_py.id
        )
    )
    db.commit()
    db.expire_all()

    rep_ready = RecommendationService(db).get_target_recommendations(user, target.id)
    assert rep_ready.total_recommendations == 1
    sql_rec = rep_ready.recommendations[0]
    assert sql_rec.provenance.requirement_id == r_sql.id
    assert sql_rec.gap_category == GapCategory.RESUME_GAP
    assert sql_rec.action.action_type == RecommendationActionType.UPDATE_RESUME_COVERAGE
    assert (
        sql_rec.completion_criteria.criteria_type
        == CompletionCriteriaType.RESUME_PARSE_CONTAINS_SKILL_CLAIM
    )
    assert cs_sql.id == sql_rec.provenance.candidate_skill_id


def test_assessment_catalog_matching_by_dimension_excludes_draft_deprecated_and_prevents_duplicates(
    db: Session,
) -> None:
    """
    - Matches by Competency.dimension (PRACTICAL_IMPLEMENTATION for EXPERIENCE, KNOWLEDGE for SKILL).
    - Ignores title-only matches and DRAFT/DEPRECATED definitions.
    - Detects INITIALIZED/IN_PROGRESS -> RESUME_IN_PROGRESS_ASSESSMENT and SUBMITTED -> AWAIT_EVALUATION.
    """
    user = _create_user(db)
    _, target = _create_profile_and_target(db, user)
    sk_py = _create_skill(db, "Python-Cat")
    sk_other = _create_skill(db, "Unrelated-Skill")

    # Title mentions Python, but competency is unrelated -> must NOT match Python
    _create_published_assessment(
        db,
        identifier="title-trap",
        title="Python Masterclass (Unrelated Competency)",
        skill=sk_other,
        dimension=CompetencyDimension.KNOWLEDGE,
    )
    # DRAFT and DEPRECATED for Python -> must NOT be recommended
    _create_published_assessment(
        db,
        identifier="py-draft",
        title="Python Draft",
        skill=sk_py,
        dimension=CompetencyDimension.KNOWLEDGE,
        status_val=AssessmentStatus.DRAFT,
    )
    _create_published_assessment(
        db,
        identifier="py-dep",
        title="Python Deprecated",
        skill=sk_py,
        dimension=CompetencyDimension.KNOWLEDGE,
        status_val=AssessmentStatus.DEPRECATED,
    )
    # Two PUBLISHED for Python: one KNOWLEDGE, one PRACTICAL_IMPLEMENTATION
    def_know = _create_published_assessment(
        db,
        identifier="py-know",
        title="Python Knowledge Check",
        skill=sk_py,
        dimension=CompetencyDimension.KNOWLEDGE,
    )
    def_prac = _create_published_assessment(
        db,
        identifier="py-prac",
        title="Python Practical Build",
        skill=sk_py,
        dimension=CompetencyDimension.PRACTICAL_IMPLEMENTATION,
    )

    # Two requirements sharing the same skill_id
    req_skill = RoleRequirement(
        candidate_target_id=target.id,
        skill_id=sk_py.id,
        requirement_text="Python language knowledge",
        requirement_type=RequirementType.SKILL,
        importance=RequirementImportance.REQUIRED,
        source_type=RequirementSourceType.JOB_DESCRIPTION,
    )
    req_exp = RoleRequirement(
        candidate_target_id=target.id,
        skill_id=sk_py.id,
        requirement_text="Practical Python implementation",
        requirement_type=RequirementType.EXPERIENCE,
        importance=RequirementImportance.PREFERRED,
        source_type=RequirementSourceType.JOB_DESCRIPTION,
    )
    db.add_all([req_skill, req_exp])
    db.flush()

    # In-progress attempt on def_know; submitted attempt on def_prac
    db.add(
        AssessmentAttempt(
            user_id=user.id,
            assessment_definition_id=def_know.id,
            status=AttemptStatus.IN_PROGRESS,
            attempt_number=1,
        )
    )
    db.add(
        AssessmentAttempt(
            user_id=user.id,
            assessment_definition_id=def_prac.id,
            status=AttemptStatus.SUBMITTED,
            attempt_number=1,
        )
    )
    db.commit()

    report = RecommendationService(db).get_target_recommendations(user, target.id)
    assert report.total_recommendations == 2
    by_req = {r.provenance.requirement_id: r for r in report.recommendations}

    # Separate provenance for each requirement sharing sk_py
    assert (
        by_req[req_skill.id].action.action_type
        == RecommendationActionType.RESUME_IN_PROGRESS_ASSESSMENT
    )
    assert by_req[req_skill.id].action.assessment_definition_id == def_know.id
    assert (
        by_req[req_exp.id].action.action_type
        == RecommendationActionType.AWAIT_EVALUATION
    )
    assert by_req[req_exp.id].action.is_waiting_state is True
    assert by_req[req_exp.id].action.assessment_definition_id == def_prac.id


def test_non_available_source_ordering_isolation_anti_leakage_and_read_only(
    db: Session,
) -> None:
    """
    Verifies:
    - Non-AVAILABLE sources yield CONNECT_OR_REFRESH_SOURCE without negative proficiency claims.
    - Deterministic lexicographic ordering across repeated runs.
    - Cross-user target access raises 404; absent profile/target returns None.
    - No rubric/answer-key secrets leak; zero DB mutations occur.
    """
    user = _create_user(db, prefix="rec_main")
    other_user = _create_user(db, prefix="rec_other")
    assert (
        RecommendationService(db).get_active_target_recommendations(other_user) is None
    )

    _, target = _create_profile_and_target(db, user)
    sk_revoked = _create_skill(db, "RevokedSkill")
    sk_req = _create_skill(db, "RequiredSkill")
    sk_pref = _create_skill(db, "PreferredSkill")

    _create_published_assessment(
        db,
        identifier="req-assess",
        title="Required Assessment",
        skill=sk_req,
        dimension=CompetencyDimension.KNOWLEDGE,
        secret_answer="TOP_SECRET_RUBRIC_KEY_999",
    )
    _link_verified_skill_evidence(
        db,
        user=user,
        skill=sk_revoked,
        outcome=VerificationOutcome.CONTRADICTED,
        access_status=EvidenceSourceStatus.REVOKED,
        source_type=EvidenceSourceType.GITHUB_REPOSITORY,
        verification_type=VerificationType.SOURCE_EXISTENCE,
    )

    now = datetime.now(UTC)
    r_pref = RoleRequirement(
        candidate_target_id=target.id,
        skill_id=sk_pref.id,
        requirement_text="Preferred Skill",
        requirement_type=RequirementType.SKILL,
        importance=RequirementImportance.PREFERRED,
        source_type=RequirementSourceType.JOB_DESCRIPTION,
        created_at=now - timedelta(minutes=2),
    )
    r_req = RoleRequirement(
        candidate_target_id=target.id,
        skill_id=sk_req.id,
        requirement_text="Required Skill",
        requirement_type=RequirementType.SKILL,
        importance=RequirementImportance.REQUIRED,
        source_type=RequirementSourceType.JOB_DESCRIPTION,
        created_at=now - timedelta(minutes=1),
    )
    r_rev = RoleRequirement(
        candidate_target_id=target.id,
        skill_id=sk_revoked.id,
        requirement_text="Revoked Source Skill",
        requirement_type=RequirementType.SKILL,
        importance=RequirementImportance.REQUIRED,
        source_type=RequirementSourceType.JOB_DESCRIPTION,
        created_at=now,
    )
    db.add_all([r_pref, r_req, r_rev])
    db.commit()

    svc = RecommendationService(db)
    rep1 = svc.get_target_recommendations(user, target.id)
    rep2 = svc.get_target_recommendations(user, target.id)

    assert [r.recommendation_key for r in rep1.recommendations] == [
        r.recommendation_key for r in rep2.recommendations
    ]
    # REQUIRED items come before PREFERRED
    assert (
        rep1.recommendations[0].provenance.importance == RequirementImportance.REQUIRED
    )
    assert (
        rep1.recommendations[1].provenance.importance == RequirementImportance.REQUIRED
    )
    assert (
        rep1.recommendations[2].provenance.importance == RequirementImportance.PREFERRED
    )

    by_req = {r.provenance.requirement_id: r for r in rep1.recommendations}
    assert (
        by_req[r_rev.id].action.action_type
        == RecommendationActionType.CONNECT_OR_REFRESH_SOURCE
    )
    assert by_req[r_rev.id].gap_category == GapCategory.EVIDENCE_GAP

    # Anti-leakage: no rubric secret in serialized report
    serialized = json.dumps(rep1.model_dump(mode="json"))
    assert "TOP_SECRET_RUBRIC_KEY_999" not in serialized

    # Read-only: zero pending ORM mutations
    assert not db.new and not db.dirty and not db.deleted

    # Cross-user isolation -> 404
    with pytest.raises(HTTPException) as exc_info:
        svc.get_target_recommendations(other_user, target.id)
    assert exc_info.value.status_code == status.HTTP_404_NOT_FOUND
