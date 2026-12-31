import os
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.models.assessment_attempt import AssessmentAttempt
from app.models.candidate_claim import CandidateClaim, ClaimOrigin, ClaimType
from app.models.candidate_skill import CandidateSkill, CandidateSkillEvidence
from app.models.evaluation import EvaluationRun
from app.models.evidence_item import EvidenceItem
from app.models.resume import Resume, ResumeStatus
from app.models.resume_parse import ParseStatus, ResumeParse
from app.models.skill import Skill
from app.models.user import User
from app.models.verification_result import VerificationResult
from app.repositories.candidate_claim import CandidateClaimRepository
from app.repositories.candidate_skill import CandidateSkillRepository
from app.repositories.resume_parse import ResumeParseRepository
from app.schemas.resume_onboarding import (
    MAX_ONBOARDING_CLAIM_TEXT_LENGTH,
    ResumeOnboardingConfirmItem,
    ResumeOnboardingConfirmRequest,
    SkillMappingStatus,
)
from app.services.parser.parser import SemanticResumeParser
from app.services.resume_onboarding_service import (
    ResumeOnboardingService,
    build_canonical_claim_text,
    normalize_claim_text,
)
from app.services.skill_service import AmbiguousSkillError, SkillService
from app.utils.json_pointer import resolve_json_pointer


def _make_user(db: Session, prefix: str) -> User:
    u = User(
        email=f"{prefix}_{uuid.uuid4().hex[:8]}@nextround.in",
        name="Onboarding User",
        hashed_password="pw",
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def test_onboarding_confirm_schemas_validation() -> None:
    sid = uuid.uuid4()
    pid = uuid.uuid4()

    valid_skill = ResumeOnboardingConfirmItem(
        canonical_path="/skills/0/skills/0",
        claim_type=ClaimType.SKILL,
        claim_text="  Python  ",
        skill_id=sid,
    )
    assert valid_skill.claim_text == "Python"
    assert valid_skill.canonical_path == "/skills/0/skills/0"

    # Non-SKILL claim cannot have skill_id
    with pytest.raises(ValidationError):
        ResumeOnboardingConfirmItem(
            canonical_path="/projects/0",
            claim_type=ClaimType.PROJECT,
            claim_text="Built API",
            skill_id=sid,
        )

    # Invalid JSON pointer
    for bad_path in ("", "skills/0", "/skills/~", "/skills/~2"):
        with pytest.raises(ValidationError):
            ResumeOnboardingConfirmItem(
                canonical_path=bad_path,
                claim_type=ClaimType.SKILL,
                claim_text="Python",
            )

    # Empty or oversized claim_text
    with pytest.raises(ValidationError):
        ResumeOnboardingConfirmItem(
            canonical_path="/skills/0/skills/0",
            claim_type=ClaimType.SKILL,
            claim_text="   ",
        )
    with pytest.raises(ValidationError):
        ResumeOnboardingConfirmItem(
            canonical_path="/skills/0/skills/0",
            claim_type=ClaimType.SKILL,
            claim_text="a" * (MAX_ONBOARDING_CLAIM_TEXT_LENGTH + 1),
        )

    # Empty claims list & extra fields forbidden
    with pytest.raises(ValidationError):
        ResumeOnboardingConfirmRequest(resume_parse_id=pid, claims=[])
    with pytest.raises(ValidationError):
        ResumeOnboardingConfirmRequest(
            resume_parse_id=pid,
            claims=[valid_skill],
            extra_field="nope",  # type: ignore[call-arg]
        )


def test_onboarding_repository_helpers_isolation_and_batching(db: Session) -> None:
    u1 = _make_user(db, "repo_u1")
    u2 = _make_user(db, "repo_u2")

    r1 = Resume(
        user_id=u1.id,
        original_filename="r1.pdf",
        storage_key=f"users/{u1.id}/resumes/{uuid.uuid4()}.pdf",
        mime_type="application/pdf",
        file_size=100,
        version=1,
        status=ResumeStatus.READY,
    )
    r2 = Resume(
        user_id=u2.id,
        original_filename="r2.pdf",
        storage_key=f"users/{u2.id}/resumes/{uuid.uuid4()}.pdf",
        mime_type="application/pdf",
        file_size=100,
        version=1,
        status=ResumeStatus.READY,
    )
    db.add_all([r1, r2])
    db.flush()

    p1 = ResumeParse(
        resume_id=r1.id,
        resume_version=1,
        parser_version="1.0.0",
        schema_version="1.0.0",
        status=ParseStatus.READY,
        canonical_data={"skills": [{"category": "Lang", "skills": ["Python"]}]},
    )
    p2 = ResumeParse(
        resume_id=r2.id,
        resume_version=1,
        parser_version="1.0.0",
        schema_version="1.0.0",
        status=ParseStatus.READY,
        canonical_data={"skills": [{"category": "Lang", "skills": ["Go"]}]},
    )
    db.add_all([p1, p2])
    db.flush()

    c1 = CandidateClaim(
        user_id=u1.id,
        resume_parse_id=p1.id,
        claim_type=ClaimType.SKILL,
        claim_text="Python",
        canonical_path="/skills/0/skills/0",
        origin=ClaimOrigin.RESUME,
    )
    c2 = CandidateClaim(
        user_id=u2.id,
        resume_parse_id=p2.id,
        claim_type=ClaimType.SKILL,
        claim_text="Go",
        canonical_path="/skills/0/skills/0",
        origin=ClaimOrigin.RESUME,
    )
    s1 = Skill(canonical_name="Python", category="Language", aliases=[])
    s2 = Skill(canonical_name="SQL", category="Database", aliases=[])
    db.add_all([c1, c2, s1, s2])
    db.flush()

    cs1 = CandidateSkill(user_id=u1.id, skill_id=s1.id)
    db.add(cs1)
    db.flush()
    db.add(CandidateSkillEvidence(candidate_skill_id=cs1.id, candidate_claim_id=c1.id))
    db.commit()

    # ResumeParseRepository.get_owned_by_id
    parse_repo = ResumeParseRepository(db)
    assert parse_repo.get_owned_by_id(p1.id, u1.id) is not None
    assert parse_repo.get_owned_by_id(p1.id, u2.id) is None

    # CandidateClaimRepository.list_by_user_and_parse
    claim_repo = CandidateClaimRepository(db)
    u1_claims = claim_repo.list_by_user_and_parse(u1.id, p1.id)
    assert [c.id for c in u1_claims] == [c1.id]
    assert list(claim_repo.list_by_user_and_parse(u2.id, p1.id)) == []

    # CandidateSkillRepository.get_by_user_and_skill_ids
    cs_repo = CandidateSkillRepository(db)
    assert list(cs_repo.get_by_user_and_skill_ids(u1.id, [])) == []
    batch = cs_repo.get_by_user_and_skill_ids(u1.id, [s1.id, s2.id, s1.id])
    assert [cs.skill_id for cs in batch] == [s1.id]
    assert list(cs_repo.get_by_user_and_skill_ids(u2.id, [s1.id])) == []


def _make_resume(db: Session, user_id: uuid.UUID, version: int = 1) -> Resume:
    resume = Resume(
        user_id=user_id,
        original_filename=f"resume_v{version}.pdf",
        storage_key=f"resumes/{user_id}/v{version}_{uuid.uuid4().hex[:6]}.pdf",
        mime_type="application/pdf",
        file_size=1024,
        version=version,
        status=ResumeStatus.UPLOADED,
    )
    db.add(resume)
    db.commit()
    db.refresh(resume)
    return resume


def _make_parse(
    db: Session,
    resume: Resume,
    *,
    status: ParseStatus = ParseStatus.READY,
    canonical_data: dict | list | None = None,
    resume_version: int | None = None,
) -> ResumeParse:
    parse = ResumeParse(
        resume_id=resume.id,
        resume_version=resume_version if resume_version is not None else resume.version,
        parser_version="deterministic-v1",
        schema_version="1.0.0",
        status=status,
        canonical_data=canonical_data,
    )
    db.add(parse)
    db.commit()
    db.refresh(parse)
    return parse


def test_preview_all_categories_pointers_skills_and_confirmed(db: Session) -> None:
    user = _make_user(db, "preview_all")
    resume = _make_resume(db, user.id)

    # Skills: exact match, alias match, ambiguous alias, unmapped
    s_python = Skill(canonical_name="Python", category="Language", aliases=["py"])
    s_react_a = Skill(canonical_name="ReactJS", category="Frontend", aliases=["js-lib"])
    s_react_b = Skill(canonical_name="VueJS", category="Frontend", aliases=["js-lib"])
    db.add_all([s_python, s_react_a, s_react_b])
    db.commit()

    canonical_data = {
        "skills": [
            {"category": "Languages", "skills": ["py", "js-lib", "Rust", "   "]},
        ],
        "projects": [
            {
                "name": "NextRound API",
                "technologies": ["FastAPI", "PostgreSQL"],
                "description": ["Built onboarding preview."],
            }
        ],
        "experience": [
            {
                "role": "Backend Engineer",
                "organization": "Acme Corp",
                "location": "Bengaluru",
                "description": ["Scaled APIs"],
            }
        ],
        "education": [
            {
                "degree": "B.Tech",
                "field_of_study": "Computer Science",
                "institution": "IIT",
            }
        ],
        "certifications": [
            {
                "name": "AWS SAA",
                "issuer": "Amazon",
                "credential_id": "AWS-123",
            }
        ],
    }
    parse = _make_parse(db, resume, canonical_data=canonical_data)

    # Pre-existing confirmed claim for Python skill
    existing_claim = CandidateClaim(
        user_id=user.id,
        claim_type=ClaimType.SKILL,
        claim_text="py",
        origin=ClaimOrigin.RESUME,
        resume_parse_id=parse.id,
        canonical_path="/skills/0/skills/0",
    )
    db.add(existing_claim)
    db.commit()
    db.refresh(existing_claim)

    claims_before = db.query(CandidateClaim).count()
    skills_before = db.query(CandidateSkill).count()
    cs_ev_before = db.query(CandidateSkillEvidence).count()

    service = ResumeOnboardingService(db)
    resp = service.preview_onboarding(user, resume.id)

    assert resp.resume_id == resume.id
    assert resp.resume_parse_id == parse.id
    assert resp.resume_version == parse.resume_version
    assert resp.total_items == len(resp.items) == 7

    # Deterministic order: skills -> projects -> experience -> education -> certifications
    assert [item.claim_type for item in resp.items] == [
        ClaimType.SKILL,
        ClaimType.SKILL,
        ClaimType.SKILL,
        ClaimType.PROJECT,
        ClaimType.EXPERIENCE,
        ClaimType.EDUCATION,
        ClaimType.CERTIFICATION,
    ]

    # Every pointer resolves against canonical_data and reproduces exact claim_text
    for item in resp.items:
        resolved = resolve_json_pointer(canonical_data, item.canonical_path)
        assert resolved is not None
        assert build_canonical_claim_text(item.claim_type, resolved) == item.claim_text

    py_item, ambig_item, unmapped_item = resp.items[0], resp.items[1], resp.items[2]
    assert py_item.canonical_path == "/skills/0/skills/0"
    assert py_item.claim_text == "py"
    assert py_item.mapping_status == SkillMappingStatus.MATCHED
    assert py_item.suggested_skill_id == s_python.id
    assert py_item.suggested_skill_name == "Python"
    assert py_item.already_confirmed is True
    assert py_item.existing_claim_id == existing_claim.id

    assert ambig_item.canonical_path == "/skills/0/skills/1"
    assert ambig_item.mapping_status == SkillMappingStatus.AMBIGUOUS
    assert ambig_item.suggested_skill_id is None
    assert ambig_item.suggested_skill_name is None
    assert ambig_item.already_confirmed is False
    assert ambig_item.existing_claim_id is None

    assert unmapped_item.canonical_path == "/skills/0/skills/2"
    assert unmapped_item.mapping_status == SkillMappingStatus.UNMAPPED
    assert unmapped_item.suggested_skill_id is None
    assert unmapped_item.already_confirmed is False

    for non_skill in resp.items[3:]:
        assert non_skill.mapping_status == SkillMappingStatus.NOT_APPLICABLE
        assert non_skill.suggested_skill_id is None
        assert non_skill.already_confirmed is False

    # Read-only guarantee
    assert db.query(CandidateClaim).count() == claims_before
    assert db.query(CandidateSkill).count() == skills_before
    assert db.query(CandidateSkillEvidence).count() == cs_ev_before


def test_preview_malformed_and_mixed_sections_safe(db: Session) -> None:
    user = _make_user(db, "preview_malformed")
    resume = _make_resume(db, user.id)
    s_sql = Skill(canonical_name="SQL", category="Database", aliases=[])
    db.add(s_sql)
    db.commit()

    canonical_data = {
        "skills": [
            "not-a-dict",
            {"category": "Bad", "skills": "not-a-list"},
            {"category": "DB", "skills": [None, 123, "", "SQL"]},
        ],
        "projects": [
            "bad-project",
            {},  # empty dict -> skipped
            {"name": "Valid Project", "description": [123, "Built it"]},
        ],
        "experience": None,
        "education": [123, {"degree": None, "institution": "State University"}],
        "certifications": [
            {"name": "", "issuer": None},
            {"name": "CKA", "issuer": "CNCF"},
        ],
    }
    _make_parse(db, resume, canonical_data=canonical_data)

    resp = ResumeOnboardingService(db).preview_onboarding(user, resume.id)
    assert resp.total_items == 4
    assert [(i.claim_type, i.canonical_path) for i in resp.items] == [
        (ClaimType.SKILL, "/skills/2/skills/3"),
        (ClaimType.PROJECT, "/projects/2"),
        (ClaimType.EDUCATION, "/education/1"),
        (ClaimType.CERTIFICATION, "/certifications/1"),
    ]
    assert resp.items[0].mapping_status == SkillMappingStatus.MATCHED
    assert resp.items[0].suggested_skill_id == s_sql.id


def test_preview_parse_selection_isolation_and_error_states(db: Session) -> None:
    owner = _make_user(db, "owner")
    other = _make_user(db, "other")
    r_owner = _make_resume(db, owner.id, version=1)
    r_other = _make_resume(db, other.id, version=1)

    p_old = _make_parse(
        db,
        r_owner,
        status=ParseStatus.READY,
        canonical_data={"skills": [{"category": "Core", "skills": ["Go"]}]},
        resume_version=1,
    )
    p_latest = _make_parse(
        db,
        r_owner,
        status=ParseStatus.READY,
        canonical_data={"skills": [{"category": "Core", "skills": ["Rust"]}]},
        resume_version=2,
    )
    p_other = _make_parse(
        db,
        r_other,
        status=ParseStatus.READY,
        canonical_data={"skills": [{"category": "Core", "skills": ["Java"]}]},
    )

    svc = ResumeOnboardingService(db)

    # Default selects latest READY parse
    latest_resp = svc.preview_onboarding(owner, r_owner.id)
    assert latest_resp.resume_parse_id == p_latest.id
    assert [i.claim_text for i in latest_resp.items] == ["Rust"]

    # Explicit older READY parse selection works
    old_resp = svc.preview_onboarding(owner, r_owner.id, parse_id=p_old.id)
    assert old_resp.resume_parse_id == p_old.id
    assert [i.claim_text for i in old_resp.items] == ["Go"]

    # Cross-user and wrong-resume parse isolation -> 404
    with pytest.raises(HTTPException) as exc_cross_user:
        svc.preview_onboarding(other, r_owner.id)
    assert exc_cross_user.value.status_code == 404

    with pytest.raises(HTTPException) as exc_wrong_resume:
        svc.preview_onboarding(owner, r_owner.id, parse_id=p_other.id)
    assert exc_wrong_resume.value.status_code == 404

    # Also test wrong-resume owned by the same user -> 404
    r_owner_other = _make_resume(db, owner.id, version=2)
    with pytest.raises(HTTPException) as exc_same_owner_wrong_resume:
        svc.preview_onboarding(owner, r_owner_other.id, parse_id=p_latest.id)
    assert exc_same_owner_wrong_resume.value.status_code == 404

    # Missing parse -> 404
    r_empty = _make_resume(db, owner.id, version=3)
    with pytest.raises(HTTPException) as exc_missing:
        svc.preview_onboarding(owner, r_empty.id)
    assert exc_missing.value.status_code == 404

    # PROCESSING -> 409
    r_proc = _make_resume(db, owner.id, version=4)
    p_proc = _make_parse(db, r_proc, status=ParseStatus.PROCESSING, canonical_data=None)
    with pytest.raises(HTTPException) as exc_proc:
        svc.preview_onboarding(owner, r_proc.id)
    assert exc_proc.value.status_code == 409
    with pytest.raises(HTTPException) as exc_proc_explicit:
        svc.preview_onboarding(owner, r_proc.id, parse_id=p_proc.id)
    assert exc_proc_explicit.value.status_code == 409

    # FAILED -> 422
    r_fail = _make_resume(db, owner.id, version=5)
    p_fail = _make_parse(db, r_fail, status=ParseStatus.FAILED, canonical_data=None)
    with pytest.raises(HTTPException) as exc_fail:
        svc.preview_onboarding(owner, r_fail.id)
    assert exc_fail.value.status_code == 422
    with pytest.raises(HTTPException) as exc_fail_explicit:
        svc.preview_onboarding(owner, r_fail.id, parse_id=p_fail.id)
    assert exc_fail_explicit.value.status_code == 422

    # Unusable canonical_data on READY parse -> 422
    r_bad_data = _make_resume(db, owner.id, version=6)
    _make_parse(db, r_bad_data, status=ParseStatus.READY, canonical_data=None)
    with pytest.raises(HTTPException) as exc_bad_data:
        svc.preview_onboarding(owner, r_bad_data.id)
    assert exc_bad_data.value.status_code == 422


def test_preview_real_parser_canonical_resume_and_shared_builder(db: Session) -> None:
    """Verify preview against a real ResumeParser-produced CanonicalResume snapshot."""
    user = _make_user(db, "parser_real")
    resume = _make_resume(db, user.id)

    resume_text = """
Jane Doe
jane@example.com

SKILLS
Languages: Python, PostgreSQL

EXPERIENCE
Senior Backend Engineer | Acme Systems | Bengaluru
Jan 2022 - Present
- Built distributed onboarding pipelines

EDUCATION
B.Tech in Computer Science, IIT Delhi
2016 - 2020

PROJECTS
NextRound Platform
Technologies: FastAPI, SQLAlchemy
- Designed deterministic resume parser

CERTIFICATIONS
AWS Certified Solutions Architect - Amazon Web Services (ID: AWS-9988)
"""
    canonical_resume = SemanticResumeParser().parse_text(resume_text)
    canonical_data = canonical_resume.model_dump(mode="json")
    _make_parse(db, resume, canonical_data=canonical_data)

    resp = ResumeOnboardingService(db).preview_onboarding(user, resume.id)

    categories_found = {item.claim_type for item in resp.items}
    assert {
        ClaimType.SKILL,
        ClaimType.PROJECT,
        ClaimType.EXPERIENCE,
        ClaimType.EDUCATION,
        ClaimType.CERTIFICATION,
    }.issubset(categories_found)

    # Shared builder must reproduce exact preview claim_text from every resolved pointer
    for item in resp.items:
        resolved = resolve_json_pointer(canonical_data, item.canonical_path)
        assert resolved is not None
        assert build_canonical_claim_text(item.claim_type, resolved) == item.claim_text


def test_canonical_claim_text_normalization_and_malformed_inputs() -> None:
    assert normalize_claim_text("  Python\t\n 3.12  ") == "Python 3.12"
    assert build_canonical_claim_text(ClaimType.SKILL, "  Fast\tAPI \n ") == "Fast API"
    assert build_canonical_claim_text(ClaimType.SKILL, "   ") is None
    assert build_canonical_claim_text(ClaimType.SKILL, 123) is None

    # Non-dict object types for object claims return None
    for ctype in (
        ClaimType.PROJECT,
        ClaimType.EXPERIENCE,
        ClaimType.EDUCATION,
        ClaimType.CERTIFICATION,
    ):
        assert build_canonical_claim_text(ctype, "not-a-dict") is None
        assert build_canonical_claim_text(ctype, {}) is None

    # Whitespace normalization across object fields & malformed nested items ignored
    project_obj = {
        "name": "  NextRound \n Core ",
        "technologies": ["  FastAPI ", None, 42, "  SQLAlchemy\t"],
        "description": ["  Built \t API ", ""],
    }
    assert (
        build_canonical_claim_text(ClaimType.PROJECT, project_obj)
        == "NextRound Core — Technologies: FastAPI, SQLAlchemy — Built API"
    )
    assert build_canonical_claim_text(ClaimType.OTHER, {"text": "ignored"}) is None


def test_preview_skill_canonical_vs_alias_collision_and_multi_alias_ambiguity(
    db: Session,
) -> None:
    """Both SkillService.resolve_skill() and batch preview treat collisions as ambiguous."""
    user = _make_user(db, "skill_collision")
    resume = _make_resume(db, user.id)

    # Canonical name of one skill collides with alias of another ("Go")
    s_go = Skill(canonical_name="Go", category="Language", aliases=[])
    s_golang = Skill(canonical_name="Golang", category="Language", aliases=["Go"])
    # Multi-alias ambiguity ("JS")
    s_node = Skill(canonical_name="Node.js", category="Backend", aliases=["JS"])
    s_browser_js = Skill(
        canonical_name="JavaScript", category="Frontend", aliases=["JS"]
    )
    db.add_all([s_go, s_golang, s_node, s_browser_js])
    db.commit()

    skill_svc = SkillService(db)
    with pytest.raises(AmbiguousSkillError):
        skill_svc.resolve_skill("Go")
    with pytest.raises(AmbiguousSkillError):
        skill_svc.resolve_skill("JS")

    canonical_data = {
        "skills": [{"category": "Core", "skills": ["Go", "JS", "  Golang  "]}]
    }
    _make_parse(db, resume, canonical_data=canonical_data)

    resp = ResumeOnboardingService(db).preview_onboarding(user, resume.id)
    assert resp.total_items == 3

    go_item, js_item, golang_item = resp.items
    assert go_item.mapping_status == SkillMappingStatus.AMBIGUOUS
    assert go_item.suggested_skill_id is None
    assert js_item.mapping_status == SkillMappingStatus.AMBIGUOUS
    assert js_item.suggested_skill_id is None
    assert golang_item.mapping_status == SkillMappingStatus.MATCHED
    assert golang_item.suggested_skill_id == s_golang.id
    assert golang_item.suggested_skill_name == "Golang"


def _auth_headers(
    client: TestClient, prefix: str = "onboard_api"
) -> tuple[dict[str, str], str]:
    email = f"{prefix}_{uuid.uuid4().hex[:8]}@nextround.in"
    password = "StrongPassword123!"
    reg = client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": password, "name": "API Candidate"},
    )
    assert reg.status_code in (200, 201), reg.text
    login = client.post(
        "/api/v1/auth/login",
        data={"username": email, "password": password},
    )
    assert login.status_code == 200, login.text
    token = login.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}, email


def test_confirm_onboarding_atomic_materialization_and_no_verification_side_effects(
    db: Session,
) -> None:
    user = _make_user(db, "confirm_atomic")
    resume = _make_resume(db, user.id)
    s_python = Skill(canonical_name="Python", category="Language", aliases=["py"])
    db.add(s_python)
    db.commit()

    canonical_data = {
        "skills": [{"category": "Lang", "skills": ["Python", "CustomDSL"]}],
        "projects": [{"name": "NextRound", "description": ["Built core"]}],
        "experience": [{"role": "SWE", "organization": "Acme"}],
        "education": [{"degree": "B.Tech", "institution": "IIT"}],
        "certifications": [{"name": "CKA", "issuer": "CNCF"}],
    }
    parse = _make_parse(db, resume, canonical_data=canonical_data)

    svc = ResumeOnboardingService(db)
    preview = svc.preview_onboarding(user, resume.id)
    assert preview.total_items == 6

    # Confirm 5 items, intentionally omitting the certification item
    to_confirm = [
        ResumeOnboardingConfirmItem(
            canonical_path=item.canonical_path,
            claim_type=item.claim_type,
            claim_text=item.claim_text,
            skill_id=item.suggested_skill_id,
        )
        for item in preview.items
        if item.claim_type != ClaimType.CERTIFICATION
    ]

    evidence_before = db.query(EvidenceItem).count()
    verification_before = db.query(VerificationResult).count()
    attempts_before = db.query(AssessmentAttempt).count()
    evals_before = db.query(EvaluationRun).count()

    resp = svc.confirm_onboarding(
        user,
        resume.id,
        ResumeOnboardingConfirmRequest(resume_parse_id=parse.id, claims=to_confirm),
    )

    assert resp.resume_id == resume.id
    assert resp.resume_parse_id == parse.id
    assert resp.created_claims_count == 5
    assert resp.reused_claims_count == 0
    assert resp.created_skills_count == 1
    assert resp.reused_skills_count == 0
    assert resp.created_skill_evidence_count == 1
    assert len(resp.claims) == 5
    assert len(resp.skills) == 1
    assert resp.skills[0].skill_id == s_python.id
    assert len(resp.skills[0].evidence_links) == 1
    assert resp.skills[0].evidence_links[0].candidate_claim_id == resp.claims[0].id
    assert resp.skills[0].evidence_links[0].evidence_item_id is None

    # Unselected certification was not persisted
    all_claims = list(
        CandidateClaimRepository(db).list_by_user_and_parse(user.id, parse.id)
    )
    assert len(all_claims) == 5
    assert all(c.origin == ClaimOrigin.RESUME for c in all_claims)
    assert all(c.claim_type != ClaimType.CERTIFICATION for c in all_claims)

    # No verification or formal assessment records created
    assert db.query(EvidenceItem).count() == evidence_before
    assert db.query(VerificationResult).count() == verification_before
    assert db.query(AssessmentAttempt).count() == attempts_before
    assert db.query(EvaluationRun).count() == evals_before


def test_confirm_idempotency_intra_batch_duplicates_and_skill_attachment(
    db: Session,
) -> None:
    user = _make_user(db, "confirm_idemp")
    resume = _make_resume(db, user.id)
    s_py = Skill(canonical_name="Python", category="Language", aliases=[])
    s_go = Skill(canonical_name="Go", category="Language", aliases=[])
    db.add_all([s_py, s_go])
    db.commit()

    canonical_data = {
        "skills": [{"category": "Lang", "skills": ["Python", "Go"]}],
    }
    parse = _make_parse(db, resume, canonical_data=canonical_data)
    svc = ResumeOnboardingService(db)

    # Intra-batch duplicate with None + s_py consolidates cleanly
    first_resp = svc.confirm_onboarding(
        user,
        resume.id,
        ResumeOnboardingConfirmRequest(
            resume_parse_id=parse.id,
            claims=[
                ResumeOnboardingConfirmItem(
                    canonical_path="/skills/0/skills/0",
                    claim_type=ClaimType.SKILL,
                    claim_text="Python",
                    skill_id=None,
                ),
                ResumeOnboardingConfirmItem(
                    canonical_path="/skills/0/skills/0",
                    claim_type=ClaimType.SKILL,
                    claim_text="Python",
                    skill_id=s_py.id,
                ),
            ],
        ),
    )
    assert first_resp.created_claims_count == 1
    assert first_resp.created_skills_count == 1
    assert first_resp.created_skill_evidence_count == 1

    # Repeated identical confirmation is idempotent
    second_resp = svc.confirm_onboarding(
        user,
        resume.id,
        ResumeOnboardingConfirmRequest(
            resume_parse_id=parse.id,
            claims=[
                ResumeOnboardingConfirmItem(
                    canonical_path="/skills/0/skills/0",
                    claim_type=ClaimType.SKILL,
                    claim_text="Python",
                    skill_id=s_py.id,
                ),
            ],
        ),
    )
    assert second_resp.created_claims_count == 0
    assert second_resp.reused_claims_count == 1
    assert second_resp.created_skills_count == 0
    assert second_resp.reused_skills_count == 1
    assert second_resp.created_skill_evidence_count == 0
    assert second_resp.claims[0].id == first_resp.claims[0].id

    # Conflicting non-null skill_ids inside one batch -> 422
    with pytest.raises(HTTPException) as exc_intra_conflict:
        svc.confirm_onboarding(
            user,
            resume.id,
            ResumeOnboardingConfirmRequest(
                resume_parse_id=parse.id,
                claims=[
                    ResumeOnboardingConfirmItem(
                        canonical_path="/skills/0/skills/1",
                        claim_type=ClaimType.SKILL,
                        claim_text="Go",
                        skill_id=s_go.id,
                    ),
                    ResumeOnboardingConfirmItem(
                        canonical_path="/skills/0/skills/1",
                        claim_type=ClaimType.SKILL,
                        claim_text="Go",
                        skill_id=s_py.id,
                    ),
                ],
            ),
        )
    assert exc_intra_conflict.value.status_code == 422

    # Confirm unmapped claim first, then attach skill_id on second confirm
    unmapped_resp = svc.confirm_onboarding(
        user,
        resume.id,
        ResumeOnboardingConfirmRequest(
            resume_parse_id=parse.id,
            claims=[
                ResumeOnboardingConfirmItem(
                    canonical_path="/skills/0/skills/1",
                    claim_type=ClaimType.SKILL,
                    claim_text="Go",
                    skill_id=None,
                )
            ],
        ),
    )
    assert unmapped_resp.created_claims_count == 1
    assert unmapped_resp.created_skills_count == 0

    attach_resp = svc.confirm_onboarding(
        user,
        resume.id,
        ResumeOnboardingConfirmRequest(
            resume_parse_id=parse.id,
            claims=[
                ResumeOnboardingConfirmItem(
                    canonical_path="/skills/0/skills/1",
                    claim_type=ClaimType.SKILL,
                    claim_text="Go",
                    skill_id=s_go.id,
                )
            ],
        ),
    )
    assert attach_resp.created_claims_count == 0
    assert attach_resp.reused_claims_count == 1
    assert attach_resp.created_skills_count == 1
    assert attach_resp.created_skill_evidence_count == 1

    # Conflicting skill mapping on already-mapped claim -> 409
    with pytest.raises(HTTPException) as exc_skill_conflict:
        svc.confirm_onboarding(
            user,
            resume.id,
            ResumeOnboardingConfirmRequest(
                resume_parse_id=parse.id,
                claims=[
                    ResumeOnboardingConfirmItem(
                        canonical_path="/skills/0/skills/1",
                        claim_type=ClaimType.SKILL,
                        claim_text="Go",
                        skill_id=s_py.id,
                    )
                ],
            ),
        )
    assert exc_skill_conflict.value.status_code == 409


def test_confirm_validation_forged_pointers_mismatched_text_unknown_skill_and_parse_states(
    db: Session,
) -> None:
    owner = _make_user(db, "confirm_val_owner")
    other = _make_user(db, "confirm_val_other")
    resume = _make_resume(db, owner.id)
    parse = _make_parse(
        db,
        resume,
        canonical_data={"skills": [{"category": "Lang", "skills": ["Python"]}]},
    )
    svc = ResumeOnboardingService(db)

    # Forged/out-of-bounds pointer -> 422
    with pytest.raises(HTTPException) as exc_ptr:
        svc.confirm_onboarding(
            owner,
            resume.id,
            ResumeOnboardingConfirmRequest(
                resume_parse_id=parse.id,
                claims=[
                    ResumeOnboardingConfirmItem(
                        canonical_path="/skills/0/skills/99",
                        claim_type=ClaimType.SKILL,
                        claim_text="Python",
                    )
                ],
            ),
        )
    assert exc_ptr.value.status_code == 422

    # Mismatched claim_text -> 422
    with pytest.raises(HTTPException) as exc_text:
        svc.confirm_onboarding(
            owner,
            resume.id,
            ResumeOnboardingConfirmRequest(
                resume_parse_id=parse.id,
                claims=[
                    ResumeOnboardingConfirmItem(
                        canonical_path="/skills/0/skills/0",
                        claim_type=ClaimType.SKILL,
                        claim_text="JavaScript",
                    )
                ],
            ),
        )
    assert exc_text.value.status_code == 422

    # Unknown skill_id -> 422
    with pytest.raises(HTTPException) as exc_skill:
        svc.confirm_onboarding(
            owner,
            resume.id,
            ResumeOnboardingConfirmRequest(
                resume_parse_id=parse.id,
                claims=[
                    ResumeOnboardingConfirmItem(
                        canonical_path="/skills/0/skills/0",
                        claim_type=ClaimType.SKILL,
                        claim_text="Python",
                        skill_id=uuid.uuid4(),
                    )
                ],
            ),
        )
    assert exc_skill.value.status_code == 422

    # Unsupported claim type OTHER -> 422
    with pytest.raises(HTTPException) as exc_other_type:
        svc.confirm_onboarding(
            owner,
            resume.id,
            ResumeOnboardingConfirmRequest(
                resume_parse_id=parse.id,
                claims=[
                    ResumeOnboardingConfirmItem(
                        canonical_path="/skills/0/skills/0",
                        claim_type=ClaimType.OTHER,
                        claim_text="Python",
                    )
                ],
            ),
        )
    assert exc_other_type.value.status_code == 422

    # Cross-user isolation -> 404
    with pytest.raises(HTTPException) as exc_cross:
        svc.confirm_onboarding(
            other,
            resume.id,
            ResumeOnboardingConfirmRequest(
                resume_parse_id=parse.id,
                claims=[
                    ResumeOnboardingConfirmItem(
                        canonical_path="/skills/0/skills/0",
                        claim_type=ClaimType.SKILL,
                        claim_text="Python",
                    )
                ],
            ),
        )
    assert exc_cross.value.status_code == 404

    # PROCESSING / FAILED parses -> 409 / 422
    p_proc = _make_parse(
        db, resume, status=ParseStatus.PROCESSING, canonical_data=None, resume_version=2
    )
    p_fail = _make_parse(
        db, resume, status=ParseStatus.FAILED, canonical_data=None, resume_version=3
    )
    valid_req_item = ResumeOnboardingConfirmItem(
        canonical_path="/skills/0/skills/0",
        claim_type=ClaimType.SKILL,
        claim_text="Python",
    )
    with pytest.raises(HTTPException) as exc_proc:
        svc.confirm_onboarding(
            owner,
            resume.id,
            ResumeOnboardingConfirmRequest(
                resume_parse_id=p_proc.id, claims=[valid_req_item]
            ),
        )
    assert exc_proc.value.status_code == 409

    with pytest.raises(HTTPException) as exc_fail:
        svc.confirm_onboarding(
            owner,
            resume.id,
            ResumeOnboardingConfirmRequest(
                resume_parse_id=p_fail.id, claims=[valid_req_item]
            ),
        )
    assert exc_fail.value.status_code == 422


def test_confirm_older_ready_parse_after_reprocessing(db: Session) -> None:
    user = _make_user(db, "reprocess")
    resume = _make_resume(db, user.id, version=1)
    p_v1 = _make_parse(
        db,
        resume,
        canonical_data={"skills": [{"category": "Core", "skills": ["Go", "SQL"]}]},
        resume_version=1,
    )
    svc = ResumeOnboardingService(db)
    v1_resp = svc.confirm_onboarding(
        user,
        resume.id,
        ResumeOnboardingConfirmRequest(
            resume_parse_id=p_v1.id,
            claims=[
                ResumeOnboardingConfirmItem(
                    canonical_path="/skills/0/skills/0",
                    claim_type=ClaimType.SKILL,
                    claim_text="Go",
                )
            ],
        ),
    )
    assert v1_resp.created_claims_count == 1

    # Reprocess resume to v2 READY parse
    p_v2 = _make_parse(
        db,
        resume,
        canonical_data={"skills": [{"category": "Core", "skills": ["Rust"]}]},
        resume_version=2,
    )
    v2_resp = svc.confirm_onboarding(
        user,
        resume.id,
        ResumeOnboardingConfirmRequest(
            resume_parse_id=p_v2.id,
            claims=[
                ResumeOnboardingConfirmItem(
                    canonical_path="/skills/0/skills/0",
                    claim_type=ClaimType.SKILL,
                    claim_text="Rust",
                )
            ],
        ),
    )
    assert v2_resp.created_claims_count == 1

    # Confirming another item from older v1 parse still works & preserves v1/v2 claims
    v1_second = svc.confirm_onboarding(
        user,
        resume.id,
        ResumeOnboardingConfirmRequest(
            resume_parse_id=p_v1.id,
            claims=[
                ResumeOnboardingConfirmItem(
                    canonical_path="/skills/0/skills/1",
                    claim_type=ClaimType.SKILL,
                    claim_text="SQL",
                )
            ],
        ),
    )
    assert v1_second.created_claims_count == 1
    assert (
        len(CandidateClaimRepository(db).list_by_user_and_parse(user.id, p_v1.id)) == 2
    )
    assert (
        len(CandidateClaimRepository(db).list_by_user_and_parse(user.id, p_v2.id)) == 1
    )


def test_confirm_atomic_rollback_on_conflict_and_integrity_error(db: Session) -> None:
    user = _make_user(db, "rollback")
    resume = _make_resume(db, user.id)
    s_py = Skill(canonical_name="Python", category="Language", aliases=[])
    s_go = Skill(canonical_name="Go", category="Language", aliases=[])
    db.add_all([s_py, s_go])
    db.commit()

    parse = _make_parse(
        db,
        resume,
        canonical_data={
            "skills": [{"category": "Core", "skills": ["Python", "Go"]}],
            "projects": [{"name": "API"}],
        },
    )
    svc = ResumeOnboardingService(db)

    # Pre-confirm Python mapped to s_py
    svc.confirm_onboarding(
        user,
        resume.id,
        ResumeOnboardingConfirmRequest(
            resume_parse_id=parse.id,
            claims=[
                ResumeOnboardingConfirmItem(
                    canonical_path="/skills/0/skills/0",
                    claim_type=ClaimType.SKILL,
                    claim_text="Python",
                    skill_id=s_py.id,
                )
            ],
        ),
    )

    claims_before = db.query(CandidateClaim).count()
    skills_before = db.query(CandidateSkill).count()
    ev_before = db.query(CandidateSkillEvidence).count()

    # Batch has a new valid project + Go skill, followed by conflicting Python->s_go
    with pytest.raises(HTTPException) as exc_conflict:
        svc.confirm_onboarding(
            user,
            resume.id,
            ResumeOnboardingConfirmRequest(
                resume_parse_id=parse.id,
                claims=[
                    ResumeOnboardingConfirmItem(
                        canonical_path="/projects/0",
                        claim_type=ClaimType.PROJECT,
                        claim_text="API",
                    ),
                    ResumeOnboardingConfirmItem(
                        canonical_path="/skills/0/skills/1",
                        claim_type=ClaimType.SKILL,
                        claim_text="Go",
                        skill_id=s_go.id,
                    ),
                    ResumeOnboardingConfirmItem(
                        canonical_path="/skills/0/skills/0",
                        claim_type=ClaimType.SKILL,
                        claim_text="Python",
                        skill_id=s_go.id,
                    ),
                ],
            ),
        )
    assert exc_conflict.value.status_code == 409
    assert db.query(CandidateClaim).count() == claims_before
    assert db.query(CandidateSkill).count() == skills_before
    assert db.query(CandidateSkillEvidence).count() == ev_before


def test_confirm_integrity_error_classification_and_rollback(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = _make_user(db, "rollback_ie")
    resume = _make_resume(db, user.id)
    parse = _make_parse(
        db,
        resume,
        canonical_data={"projects": [{"name": "API"}]},
    )
    svc = ResumeOnboardingService(db)
    req = ResumeOnboardingConfirmRequest(
        resume_parse_id=parse.id,
        claims=[
            ResumeOnboardingConfirmItem(
                canonical_path="/projects/0",
                claim_type=ClaimType.PROJECT,
                claim_text="API",
            )
        ],
    )

    # Simulated IntegrityError for uq_candidate_skills_user_skill -> 409
    def _raise_uq_skill(*_args: object, **_kwargs: object) -> object:
        raise IntegrityError(
            "INSERT INTO candidate_skills",
            {},
            Exception(
                "UNIQUE constraint failed: candidate_skills.user_id, candidate_skills.skill_id"
            ),
        )

    monkeypatch.setattr(svc, "_apply_confirmation_atomically", _raise_uq_skill)
    with pytest.raises(HTTPException) as exc_sim_uq:
        svc.confirm_onboarding(user, resume.id, req)
    assert exc_sim_uq.value.status_code == 409
    assert db.execute(text("SELECT 1")).scalar_one() == 1

    # Simulated unrelated IntegrityError -> re-raised & session rolled back cleanly
    user2 = _make_user(db, "rollback_ie2")
    resume2 = _make_resume(db, user2.id)
    parse2 = _make_parse(
        db,
        resume2,
        canonical_data={"projects": [{"name": "API"}]},
    )
    svc2 = ResumeOnboardingService(db)
    req2 = ResumeOnboardingConfirmRequest(
        resume_parse_id=parse2.id,
        claims=[
            ResumeOnboardingConfirmItem(
                canonical_path="/projects/0",
                claim_type=ClaimType.PROJECT,
                claim_text="API",
            )
        ],
    )

    def _raise_unrelated(*_args: object, **_kwargs: object) -> object:
        raise IntegrityError(
            "INSERT", {}, Exception("NOT NULL constraint failed: other")
        )

    monkeypatch.setattr(svc2, "_apply_confirmation_atomically", _raise_unrelated)
    with pytest.raises(IntegrityError):
        svc2.confirm_onboarding(user2, resume2.id, req2)
    assert db.execute(text("SELECT 1")).scalar_one() == 1


def test_api_onboarding_preview_and_confirm_endpoints(
    client: TestClient, db: Session
) -> None:
    headers_owner, owner_email = _auth_headers(client, "api_owner")
    headers_other, _ = _auth_headers(client, "api_other")
    owner = db.query(User).filter(User.email == owner_email).one()

    s_py = Skill(canonical_name="Python", category="Language", aliases=["py"])
    db.add(s_py)
    db.commit()

    resume = _make_resume(db, owner.id)
    parse = _make_parse(
        db,
        resume,
        canonical_data={
            "skills": [{"category": "Lang", "skills": ["py"]}],
            "projects": [{"name": "Portal"}],
        },
    )

    # Unauthenticated -> 401
    assert (
        client.get(f"/api/v1/resumes/{resume.id}/onboarding/preview").status_code == 401
    )
    assert (
        client.post(
            f"/api/v1/resumes/{resume.id}/onboarding/confirm",
            json={"resume_parse_id": str(parse.id), "claims": []},
        ).status_code
        == 401
    )

    # Preview -> 200
    prev_res = client.get(
        f"/api/v1/resumes/{resume.id}/onboarding/preview",
        headers=headers_owner,
        params={"parse_id": str(parse.id)},
    )
    assert prev_res.status_code == 200, prev_res.text
    prev_body = prev_res.json()
    assert prev_body["resume_parse_id"] == str(parse.id)
    assert prev_body["total_items"] == 2
    assert prev_body["items"][0]["suggested_skill_id"] == str(s_py.id)

    # Cross-user preview/confirm -> 404
    assert (
        client.get(
            f"/api/v1/resumes/{resume.id}/onboarding/preview", headers=headers_other
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/api/v1/resumes/{resume.id}/onboarding/confirm",
            headers=headers_other,
            json={
                "resume_parse_id": str(parse.id),
                "claims": [
                    {
                        "canonical_path": "/projects/0",
                        "claim_type": "PROJECT",
                        "claim_text": "Portal",
                    }
                ],
            },
        ).status_code
        == 404
    )

    # Mismatched claim_text -> 422
    bad_confirm = client.post(
        f"/api/v1/resumes/{resume.id}/onboarding/confirm",
        headers=headers_owner,
        json={
            "resume_parse_id": str(parse.id),
            "claims": [
                {
                    "canonical_path": "/projects/0",
                    "claim_type": "PROJECT",
                    "claim_text": "Tampered",
                }
            ],
        },
    )
    assert bad_confirm.status_code == 422

    # Valid confirm -> 200
    ok_confirm = client.post(
        f"/api/v1/resumes/{resume.id}/onboarding/confirm",
        headers=headers_owner,
        json={
            "resume_parse_id": str(parse.id),
            "claims": [
                {
                    "canonical_path": "/skills/0/skills/0",
                    "claim_type": "SKILL",
                    "claim_text": "py",
                    "skill_id": str(s_py.id),
                },
                {
                    "canonical_path": "/projects/0",
                    "claim_type": "PROJECT",
                    "claim_text": "Portal",
                },
            ],
        },
    )
    assert ok_confirm.status_code == 200, ok_confirm.text
    confirm_body = ok_confirm.json()
    assert confirm_body["created_claims_count"] == 2
    assert confirm_body["created_skills_count"] == 1
    assert confirm_body["created_skill_evidence_count"] == 1


def test_postgresql_confirm_onboarding_concurrency() -> None:
    db_url = os.environ.get("DATABASE_URL", "")
    if not db_url.startswith("postgresql"):
        pytest.skip(
            "PostgreSQL concurrency test requires a live PostgreSQL DATABASE_URL."
        )

    engine = create_engine(db_url)
    session_local = sessionmaker(bind=engine)
    setup_db = session_local()
    user_id: uuid.UUID | None = None
    skill_id: uuid.UUID | None = None
    resume_id: uuid.UUID | None = None
    parse_id: uuid.UUID | None = None

    try:
        user = _make_user(setup_db, "pg_conc")
        skill = Skill(
            canonical_name=f"PGSkill_{uuid.uuid4().hex[:6]}",
            category="Backend",
            aliases=[],
        )
        setup_db.add(skill)
        setup_db.commit()
        setup_db.refresh(skill)

        resume = _make_resume(setup_db, user.id)
        parse = _make_parse(
            setup_db,
            resume,
            canonical_data={
                "skills": [{"category": "Core", "skills": [skill.canonical_name]}]
            },
        )
        user_id = user.id
        skill_id = skill.id
        resume_id = resume.id
        parse_id = parse.id
        skill_name = skill.canonical_name
    finally:
        setup_db.close()

    def _worker() -> tuple[int, int]:
        wdb = session_local()
        try:
            u = wdb.get(User, user_id)
            assert u is not None
            assert (
                resume_id is not None and parse_id is not None and skill_id is not None
            )
            res = ResumeOnboardingService(wdb).confirm_onboarding(
                u,
                resume_id,
                ResumeOnboardingConfirmRequest(
                    resume_parse_id=parse_id,
                    claims=[
                        ResumeOnboardingConfirmItem(
                            canonical_path="/skills/0/skills/0",
                            claim_type=ClaimType.SKILL,
                            claim_text=skill_name,
                            skill_id=skill_id,
                        )
                    ],
                ),
            )
            return res.created_claims_count, res.created_skills_count
        finally:
            wdb.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: _worker(), range(4)))

    assert sum(r[0] for r in results) == 1
    assert sum(r[1] for r in results) == 1
