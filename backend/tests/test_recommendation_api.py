import json
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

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
from app.services.candidate_intelligence_service import CandidateIntelligenceService
from app.services.candidate_skill_coverage_service import (
    CandidateSkillCoverageService,
)
from app.services.role_gap_analysis_service import RoleGapAnalysisService
from tests.test_role_gap_analysis import get_auth_headers


def _create_target(
    db: Session,
    user: User,
    *,
    role_title: str = "Backend Engineer",
    company: str | None = "NextRound",
    is_active: bool = True,
) -> CandidateTarget:
    profile = db.query(CandidateProfile).filter_by(user_id=user.id).first()
    if not profile:
        profile = CandidateProfile(user_id=user.id)
        db.add(profile)
        db.flush()

    target = CandidateTarget(
        candidate_profile_id=profile.id,
        role_title=role_title,
        company=company,
        is_active=is_active,
    )
    db.add(target)
    db.commit()
    db.refresh(target)
    return target


def _create_skill(db: Session, name: str, category: str = "Backend") -> Skill:
    skill = Skill(canonical_name=name, category=category, aliases=[])
    db.add(skill)
    db.flush()
    return skill


def _seed_diverse_target_scenario(
    db: Session,
    user: User,
    *,
    is_active: bool = True,
) -> tuple[CandidateTarget, dict[str, RoleRequirement]]:
    """
    Create a target with 5 requirements spanning distinct categories & importances:
    1. Python (REQUIRED, SKILL) -> CONTRADICTED -> KNOWLEDGE_GAP
    2. PostgreSQL (REQUIRED, SKILL) -> MISSING_RECORDED_COVERAGE -> EVIDENCE_GAP
    3. Docker (PREFERRED, SKILL) -> SUPPORTED_EVIDENCE + READY parse without claim -> RESUME_GAP
    4. UnmappedSoft (UNSPECIFIED, OTHER, skill_id=None) -> UNMAPPED_REQUIREMENT
    5. FastAPI (REQUIRED, SKILL) -> SUPPORTED_EVIDENCE + READY parse WITH resume claim -> Resolved (omitted)
    """
    target = _create_target(db, user, is_active=is_active)
    py = _create_skill(db, f"Python_{uuid.uuid4().hex[:6]}")
    pg = _create_skill(db, f"PostgreSQL_{uuid.uuid4().hex[:6]}")
    docker = _create_skill(db, f"Docker_{uuid.uuid4().hex[:6]}")
    fastapi = _create_skill(db, f"FastAPI_{uuid.uuid4().hex[:6]}")

    # Resume + READY parse
    resume = Resume(
        user_id=user.id,
        version=1,
        original_filename="resume.pdf",
        storage_key=f"resumes/{user.id}/resume.pdf",
        mime_type="application/pdf",
        file_size=1024,
        status=ResumeStatus.READY,
    )
    db.add(resume)
    db.flush()
    parse = ResumeParse(
        resume_id=resume.id,
        resume_version=1,
        parser_version="v1",
        schema_version="v1",
        status=ParseStatus.READY,
    )
    db.add(parse)
    db.flush()

    # Private evidence source with secret query token that MUST NEVER leak
    secret_src = EvidenceSource(
        user_id=user.id,
        source_type=EvidenceSourceType.GITHUB_REPOSITORY,
        source_uri="https://github.com/acme/private-repo?token=super_secret_token_999",
        access_mode=AccessMode.PUBLIC,
        access_status=EvidenceSourceStatus.AVAILABLE,
    )
    db.add(secret_src)
    db.flush()

    # 1. Python -> CONTRADICTED verification (KNOWLEDGE_GAP)
    cs_py = CandidateSkill(user_id=user.id, skill_id=py.id)
    db.add(cs_py)
    db.flush()
    ei_py = EvidenceItem(
        evidence_source_id=secret_src.id,
        evidence_type=EvidenceType.ASSESSMENT_RESULT,
        description="Python Assessment",
        source_locator="py-1",
    )
    db.add(ei_py)
    db.flush()
    db.add(
        CandidateSkillEvidence(candidate_skill_id=cs_py.id, evidence_item_id=ei_py.id)
    )
    vr_py = VerificationResult(
        evidence_source_id=secret_src.id,
        verification_type=VerificationType.ASSESSMENT,
        outcome=VerificationOutcome.CONTRADICTED,
        method_version="v1",
        explanation="INTERNAL_EVALUATOR_SECRET_NOTE: failed rubric item",
        checked_at=datetime.now(UTC),
    )
    db.add(vr_py)
    db.flush()
    db.add(
        VerificationEvidence(verification_result_id=vr_py.id, evidence_item_id=ei_py.id)
    )

    # Assessment catalog with internal rubric description that MUST NEVER leak
    comp = Competency(
        identifier=f"comp-py-{uuid.uuid4().hex[:6]}",
        name="Py Comp",
        description="Py Comp Desc",
        dimension=CompetencyDimension.KNOWLEDGE,
        skill_id=py.id,
        is_active=True,
    )
    db.add(comp)
    db.flush()
    defn = AssessmentDefinition(
        identifier=f"py-mcq-{uuid.uuid4().hex[:6]}",
        version=1,
        title="Python Core Assessment",
        description="Public assessment description",
        assessment_type=AssessmentType.CONCEPTUAL_KNOWLEDGE,
        difficulty=AssessmentDifficulty.INTERMEDIATE,
        duration_minutes=30,
        status=AssessmentStatus.PUBLISHED,
    )
    db.add(defn)
    db.flush()
    task = AssessmentTask(
        assessment_definition_id=defn.id,
        competency_id=comp.id,
        identifier=f"task-{uuid.uuid4().hex[:6]}",
        task_type=TaskType.MULTIPLE_CHOICE,
        order_index=0,
        title="Task 1",
        prompt="Prompt",
        payload={"choices": [{"id": "a", "text": "Option A"}]},
        task_metadata={},
    )
    db.add(task)
    db.flush()
    rubric = EvaluationRubric(
        task_id=task.id,
        evaluation_mode=EvaluationMode.AUTOMATED,
        criteria=[{"id": "c1", "name": "SECRET_RUBRIC_CRITERION_XYZ"}],
        rubric_metadata={"reviewer_secret": "INTERNAL_REVIEWER_ONLY"},
    )
    db.add(rubric)
    db.flush()

    # 3. Docker -> SUPPORTED_EVIDENCE without resume claim (RESUME_GAP)
    cs_docker = CandidateSkill(user_id=user.id, skill_id=docker.id)
    db.add(cs_docker)
    db.flush()
    ei_docker = EvidenceItem(
        evidence_source_id=secret_src.id,
        evidence_type=EvidenceType.REPOSITORY_METADATA,
        description="Dockerfiles",
        source_locator="docker-1",
    )
    db.add(ei_docker)
    db.flush()
    db.add(
        CandidateSkillEvidence(
            candidate_skill_id=cs_docker.id, evidence_item_id=ei_docker.id
        )
    )
    vr_docker = VerificationResult(
        evidence_source_id=secret_src.id,
        verification_type=VerificationType.SOURCE_EXISTENCE,
        outcome=VerificationOutcome.SUPPORTED,
        method_version="v1",
        explanation="Supported Docker evidence",
        checked_at=datetime.now(UTC),
    )
    db.add(vr_docker)
    db.flush()
    db.add(
        VerificationEvidence(
            verification_result_id=vr_docker.id, evidence_item_id=ei_docker.id
        )
    )

    # 5. FastAPI -> SUPPORTED_EVIDENCE WITH resume claim from READY parse (Resolved)
    cs_fa = CandidateSkill(user_id=user.id, skill_id=fastapi.id)
    db.add(cs_fa)
    db.flush()
    claim_fa = CandidateClaim(
        user_id=user.id,
        resume_parse_id=parse.id,
        origin=ClaimOrigin.RESUME,
        claim_type=ClaimType.SKILL,
        claim_text="FastAPI",
        canonical_path="skills[0]",
    )
    db.add(claim_fa)
    db.flush()
    db.add(
        CandidateSkillEvidence(
            candidate_skill_id=cs_fa.id, candidate_claim_id=claim_fa.id
        )
    )
    ei_fa = EvidenceItem(
        evidence_source_id=secret_src.id,
        evidence_type=EvidenceType.REPOSITORY_METADATA,
        description="FastAPI Service",
        source_locator="fa-1",
    )
    db.add(ei_fa)
    db.flush()
    db.add(
        CandidateSkillEvidence(candidate_skill_id=cs_fa.id, evidence_item_id=ei_fa.id)
    )
    vr_fa = VerificationResult(
        evidence_source_id=secret_src.id,
        candidate_claim_id=claim_fa.id,
        verification_type=VerificationType.CLAIM_SUPPORT,
        outcome=VerificationOutcome.SUPPORTED,
        method_version="v1",
        explanation="Supported FastAPI evidence",
        checked_at=datetime.now(UTC),
    )
    db.add(vr_fa)
    db.flush()

    base_time = datetime(2026, 1, 1, tzinfo=UTC)
    req_py = RoleRequirement(
        candidate_target_id=target.id,
        skill_id=py.id,
        requirement_text="Python backend",
        requirement_type=RequirementType.SKILL,
        importance=RequirementImportance.REQUIRED,
        source_type=RequirementSourceType.JOB_DESCRIPTION,
        created_at=base_time,
    )
    req_pg = RoleRequirement(
        candidate_target_id=target.id,
        skill_id=pg.id,
        requirement_text="PostgreSQL tuning",
        requirement_type=RequirementType.SKILL,
        importance=RequirementImportance.REQUIRED,
        source_type=RequirementSourceType.JOB_DESCRIPTION,
        created_at=base_time + timedelta(seconds=1),
    )
    req_docker = RoleRequirement(
        candidate_target_id=target.id,
        skill_id=docker.id,
        requirement_text="Docker containers",
        requirement_type=RequirementType.SKILL,
        importance=RequirementImportance.PREFERRED,
        source_type=RequirementSourceType.JOB_DESCRIPTION,
        created_at=base_time + timedelta(seconds=2),
    )
    req_unmapped = RoleRequirement(
        candidate_target_id=target.id,
        skill_id=None,
        requirement_text="Strong communication skills",
        requirement_type=RequirementType.OTHER,
        importance=RequirementImportance.UNSPECIFIED,
        source_type=RequirementSourceType.JOB_DESCRIPTION,
        created_at=base_time + timedelta(seconds=3),
    )
    req_fa = RoleRequirement(
        candidate_target_id=target.id,
        skill_id=fastapi.id,
        requirement_text="FastAPI APIs",
        requirement_type=RequirementType.SKILL,
        importance=RequirementImportance.REQUIRED,
        source_type=RequirementSourceType.JOB_DESCRIPTION,
        created_at=base_time + timedelta(seconds=4),
    )
    db.add_all([req_py, req_pg, req_docker, req_unmapped, req_fa])
    db.commit()

    return target, {
        "python": req_py,
        "postgres": req_pg,
        "docker": req_docker,
        "unmapped": req_unmapped,
        "fastapi": req_fa,
    }


def test_recommendations_api_requires_auth(client: TestClient) -> None:
    tid = uuid.uuid4()
    res1 = client.get(f"/api/v1/candidate/targets/{tid}/recommendations")
    res2 = client.get(f"/api/v1/candidate-targets/{tid}/recommendations")
    assert res1.status_code == status.HTTP_401_UNAUTHORIZED
    assert res2.status_code == status.HTTP_401_UNAUTHORIZED


def test_recommendations_api_ownership_and_missing_and_inactive_targets(
    client: TestClient, db: Session
) -> None:
    email_a = f"rec_a_{uuid.uuid4().hex[:6]}@nextround.in"
    email_b = f"rec_b_{uuid.uuid4().hex[:6]}@nextround.in"
    headers_a = get_auth_headers(client, email_a)
    headers_b = get_auth_headers(client, email_b)
    user_a = db.query(User).filter(User.email == email_a).one()

    inactive_target, _ = _seed_diverse_target_scenario(db, user_a, is_active=False)

    # Cross-user access -> 404
    res_cross = client.get(
        f"/api/v1/candidate/targets/{inactive_target.id}/recommendations",
        headers=headers_b,
    )
    assert res_cross.status_code == status.HTTP_404_NOT_FOUND

    # Missing target -> 404
    res_missing = client.get(
        f"/api/v1/candidate/targets/{uuid.uuid4()}/recommendations",
        headers=headers_a,
    )
    assert res_missing.status_code == status.HTTP_404_NOT_FOUND

    # Owned inactive (historical) target -> 200 OK (consistent with gap-analysis)
    res_inactive = client.get(
        f"/api/v1/candidate/targets/{inactive_target.id}/recommendations",
        headers=headers_a,
    )
    assert res_inactive.status_code == status.HTTP_200_OK
    assert res_inactive.json()["candidate_target_id"] == str(inactive_target.id)

    # Also verify canonical /candidate-targets/{id}/recommendations route works identically
    res_alias = client.get(
        f"/api/v1/candidate-targets/{inactive_target.id}/recommendations",
        headers=headers_a,
    )
    assert res_alias.status_code == status.HTTP_200_OK
    assert (
        res_alias.json()["total_recommendations"]
        == res_inactive.json()["total_recommendations"]
    )


def test_recommendations_api_filters_pagination_sorting_and_summaries(
    client: TestClient, db: Session
) -> None:
    email = f"rec_filter_{uuid.uuid4().hex[:6]}@nextround.in"
    headers = get_auth_headers(client, email)
    user = db.query(User).filter(User.email == email).one()
    target, reqs = _seed_diverse_target_scenario(db, user, is_active=True)

    # Full report: 4 active recommendations (FastAPI is satisfied/resolved and omitted)
    res_full = client.get(
        f"/api/v1/candidate/targets/{target.id}/recommendations",
        headers=headers,
    )
    assert res_full.status_code == status.HTTP_200_OK
    full_data = res_full.json()
    assert full_data["total_recommendations"] == 4
    assert full_data["role_title"] == "Backend Engineer"
    assert full_data["company"] == "NextRound"
    assert len(full_data["audit_disclaimers"]) >= 1
    assert full_data["category_summary"]["KNOWLEDGE_GAP"] == 1
    assert full_data["category_summary"]["EVIDENCE_GAP"] == 1
    assert full_data["category_summary"]["RESUME_GAP"] == 1
    assert full_data["category_summary"]["UNMAPPED_REQUIREMENT"] == 1
    assert full_data["importance_summary"]["REQUIRED"] == 2
    assert full_data["importance_summary"]["PREFERRED"] == 1
    assert full_data["importance_summary"]["UNSPECIFIED"] == 1

    # Deterministic order: REQUIRED+KNOWLEDGE (py), REQUIRED+EVIDENCE (pg), PREFERRED+RESUME (docker), UNSPECIFIED+UNMAPPED
    full_req_ids = [
        r["provenance"]["requirement_id"] for r in full_data["recommendations"]
    ]
    assert full_req_ids == [
        str(reqs["python"].id),
        str(reqs["postgres"].id),
        str(reqs["docker"].id),
        str(reqs["unmapped"].id),
    ]

    # Filter by gap_category -> items filtered, totals/summaries still reflect complete report
    res_cat = client.get(
        f"/api/v1/candidate/targets/{target.id}/recommendations?gap_category=EVIDENCE_GAP",
        headers=headers,
    )
    assert res_cat.status_code == status.HTTP_200_OK
    cat_data = res_cat.json()
    assert cat_data["total_recommendations"] == 4
    assert cat_data["category_summary"]["KNOWLEDGE_GAP"] == 1
    assert len(cat_data["recommendations"]) == 1
    assert cat_data["recommendations"][0]["provenance"]["requirement_id"] == str(
        reqs["postgres"].id
    )

    # Filter by importance + gap_category combination
    res_combo = client.get(
        f"/api/v1/candidate/targets/{target.id}/recommendations?gap_category=KNOWLEDGE_GAP&importance=REQUIRED",
        headers=headers,
    )
    assert res_combo.status_code == status.HTTP_200_OK
    assert len(res_combo.json()["recommendations"]) == 1
    assert res_combo.json()["recommendations"][0]["provenance"][
        "requirement_id"
    ] == str(reqs["python"].id)

    res_empty_combo = client.get(
        f"/api/v1/candidate/targets/{target.id}/recommendations?gap_category=KNOWLEDGE_GAP&importance=PREFERRED",
        headers=headers,
    )
    assert res_empty_combo.status_code == status.HTTP_200_OK
    assert res_empty_combo.json()["recommendations"] == []
    assert res_empty_combo.json()["total_recommendations"] == 4

    # include_resolved=true vs false (Phase 5.2 synthesizes active items only)
    res_inc_res = client.get(
        f"/api/v1/candidate/targets/{target.id}/recommendations?include_resolved=true",
        headers=headers,
    )
    assert res_inc_res.status_code == status.HTTP_200_OK
    assert [r["recommendation_key"] for r in res_inc_res.json()["recommendations"]] == [
        r["recommendation_key"] for r in full_data["recommendations"]
    ]

    # Pagination across pages preserves exact deterministic order
    page1 = client.get(
        f"/api/v1/candidate/targets/{target.id}/recommendations?limit=2&offset=0",
        headers=headers,
    ).json()
    page2 = client.get(
        f"/api/v1/candidate/targets/{target.id}/recommendations?limit=2&offset=2",
        headers=headers,
    ).json()
    page3 = client.get(
        f"/api/v1/candidate/targets/{target.id}/recommendations?limit=2&offset=10",
        headers=headers,
    ).json()
    assert page1["total_recommendations"] == 4
    assert page2["total_recommendations"] == 4
    assert [
        r["recommendation_key"]
        for r in page1["recommendations"] + page2["recommendations"]
    ] == [r["recommendation_key"] for r in full_data["recommendations"]]
    assert page3["recommendations"] == []

    # Invalid pagination bounds -> 422
    assert (
        client.get(
            f"/api/v1/candidate/targets/{target.id}/recommendations?limit=0",
            headers=headers,
        ).status_code
        == status.HTTP_422_UNPROCESSABLE_ENTITY
    )
    assert (
        client.get(
            f"/api/v1/candidate/targets/{target.id}/recommendations?limit=101",
            headers=headers,
        ).status_code
        == status.HTTP_422_UNPROCESSABLE_ENTITY
    )
    assert (
        client.get(
            f"/api/v1/candidate/targets/{target.id}/recommendations?offset=-1",
            headers=headers,
        ).status_code
        == status.HTTP_422_UNPROCESSABLE_ENTITY
    )


def test_recommendations_api_no_sensitive_leak_and_read_only(
    client: TestClient, db: Session
) -> None:
    email = f"rec_sec_{uuid.uuid4().hex[:6]}@nextround.in"
    headers = get_auth_headers(client, email)
    user = db.query(User).filter(User.email == email).one()
    target, _ = _seed_diverse_target_scenario(db, user, is_active=True)

    res = client.get(
        f"/api/v1/candidate/targets/{target.id}/recommendations",
        headers=headers,
    )
    assert res.status_code == status.HTTP_200_OK
    serialized = json.dumps(res.json())
    assert "SECRET_RUBRIC_CRITERION_XYZ" not in serialized
    assert "INTERNAL_REVIEWER_ONLY" not in serialized
    assert "INTERNAL_EVALUATOR_SECRET_NOTE" not in serialized
    assert "super_secret_token_999" not in serialized

    # Verify read-only: no dirty/new/deleted session state
    assert not db.new
    assert not db.dirty
    assert not db.deleted


def test_intelligence_overview_recommendations_integration(
    client: TestClient, db: Session, monkeypatch
) -> None:
    # 1. User with no active target -> recommendations=None
    email_no_target = f"intel_notarget_{uuid.uuid4().hex[:6]}@nextround.in"
    headers_no_target = get_auth_headers(client, email_no_target)
    res_none = client.get(
        "/api/v1/candidate-profile/intelligence-overview",
        headers=headers_no_target,
    )
    assert res_none.status_code == status.HTTP_200_OK
    data_none = res_none.json()
    assert data_none["target_alignment"] is None
    assert data_none["recommendations"] is None
    assert "skill_coverage" in data_none
    assert "evidence_sources" in data_none

    # 2. User with active target -> bounded preview matching dedicated endpoint ordering
    email = f"intel_active_{uuid.uuid4().hex[:6]}@nextround.in"
    headers = get_auth_headers(client, email)
    user = db.query(User).filter(User.email == email).one()
    target, _ = _seed_diverse_target_scenario(db, user, is_active=True)

    gap_calls = 0
    cov_calls = 0
    orig_gap = RoleGapAnalysisService.analyze_target_gaps
    orig_cov = CandidateSkillCoverageService.get_coverage_report

    def spy_gap(self, *args, **kwargs):
        nonlocal gap_calls
        gap_calls += 1
        return orig_gap(self, *args, **kwargs)

    def spy_cov(self, *args, **kwargs):
        nonlocal cov_calls
        cov_calls += 1
        return orig_cov(self, *args, **kwargs)

    monkeypatch.setattr(RoleGapAnalysisService, "analyze_target_gaps", spy_gap)
    monkeypatch.setattr(CandidateSkillCoverageService, "get_coverage_report", spy_cov)

    res_overview = client.get(
        "/api/v1/candidate-profile/intelligence-overview?recommendations_preview_limit=2",
        headers=headers,
    )
    assert res_overview.status_code == status.HTTP_200_OK
    overview = res_overview.json()

    # Zero duplicate gap/coverage calculations
    assert gap_calls == 1
    assert cov_calls == 1

    rec_summary = overview["recommendations"]
    assert rec_summary is not None
    assert rec_summary["total_active_recommendations"] == 4
    assert rec_summary["category_summary"]["KNOWLEDGE_GAP"] == 1
    assert len(rec_summary["top_recommendations"]) == 2

    # Verify preview ordering matches dedicated endpoint
    monkeypatch.undo()
    res_dedicated = client.get(
        f"/api/v1/candidate/targets/{target.id}/recommendations?limit=2&offset=0",
        headers=headers,
    )
    assert res_dedicated.status_code == status.HTTP_200_OK
    assert [r["recommendation_key"] for r in rec_summary["top_recommendations"]] == [
        r["recommendation_key"] for r in res_dedicated.json()["recommendations"]
    ]

    # Direct service call with no active target also returns None
    user_no_target = db.query(User).filter(User.email == email_no_target).one()
    svc_overview = CandidateIntelligenceService(db).get_intelligence_overview(
        user_no_target
    )
    assert svc_overview.recommendations is None
