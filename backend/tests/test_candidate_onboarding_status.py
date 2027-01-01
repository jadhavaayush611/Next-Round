import uuid
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.orm import Session, sessionmaker

from app.core.security import create_access_token, get_password_hash
from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.assessment_definition import (
    AssessmentDefinition,
    AssessmentDifficulty,
    AssessmentStatus,
    AssessmentType,
)
from app.models.candidate_claim import CandidateClaim, ClaimOrigin, ClaimType
from app.models.candidate_discipline import CandidateDiscipline
from app.models.candidate_profile import CandidateProfile
from app.models.candidate_skill import CandidateSkill
from app.models.candidate_target import CandidateTarget
from app.models.evidence_source import (
    AccessMode,
    EvidenceSource,
    EvidenceSourceStatus,
    EvidenceSourceType,
)
from app.models.practice import PracticeSession, PracticeSessionStatus
from app.models.resume import Resume, ResumeStatus
from app.models.resume_parse import ParseStatus, ResumeParse
from app.models.skill import Skill
from app.models.study_plan import StudyPlan, StudyPlanStatus
from app.models.taxonomy import EngineeringDiscipline
from app.models.user import User
from app.services.candidate_onboarding_status_service import (
    SANITIZED_PARSE_FAILURE_MESSAGE,
    CandidateOnboardingStatusService,
)
from tests.postgres_harness import PostgresSchemaHarness


def _create_user(db: Session, prefix: str = "onb") -> User:
    user = User(
        email=f"{prefix}-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password=get_password_hash("StrongPassword123!"),
        full_name="Onboarding Candidate",
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _auth_headers(user: User) -> dict[str, str]:
    token = create_access_token(
        subject=user.id,
        token_version=user.token_version,
    )
    return {"Authorization": f"Bearer {token}"}


def _create_discipline(db: Session) -> EngineeringDiscipline:
    disc = EngineeringDiscipline(
        identifier=f"disc-{uuid.uuid4().hex[:8]}",
        name=f"Discipline {uuid.uuid4().hex[:6]}",
        description="Test discipline",
        is_active=True,
    )
    db.add(disc)
    db.commit()
    db.refresh(disc)
    return disc


def _create_skill(db: Session) -> Skill:
    skill = Skill(
        canonical_name=f"Skill-{uuid.uuid4().hex[:8]}",
        category="Backend",
        aliases=[],
    )
    db.add(skill)
    db.commit()
    db.refresh(skill)
    return skill


@contextmanager
def _capture_sql(db: Session) -> Generator[list[str], None, None]:
    statements: list[str] = []
    bind = db.get_bind()

    def _listener(
        _conn: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        statements.append(statement)

    event.listen(bind, "before_cursor_execute", _listener)
    try:
        yield statements
    finally:
        event.remove(bind, "before_cursor_execute", _listener)


def test_onboarding_status_requires_auth(client: TestClient) -> None:
    resp = client.get("/api/v1/candidate-profile/onboarding-status")
    assert resp.status_code == 401


def test_onboarding_status_no_profile_returns_200_and_does_not_create_profile(
    client: TestClient, db: Session
) -> None:
    user = _create_user(db, "no-profile")

    resp = client.get(
        "/api/v1/candidate-profile/onboarding-status",
        headers=_auth_headers(user),
    )
    assert resp.status_code == 200
    body = resp.json()

    assert body["required_onboarding"] == {
        "has_profile": False,
        "has_discipline": False,
        "has_active_target": False,
        "has_skills_claims_or_ready_resume": False,
        "is_onboarding_complete": False,
        "next_required_step": "CREATE_PROFILE",
        "steps": [
            {
                "step_id": "CREATE_PROFILE",
                "label": "Create candidate profile",
                "description": "Create your candidate placement profile.",
                "completed": False,
            },
            {
                "step_id": "SELECT_DISCIPLINE",
                "label": "Select engineering discipline",
                "description": "Choose at least one engineering discipline.",
                "completed": False,
            },
            {
                "step_id": "SELECT_TARGET",
                "label": "Set active target role",
                "description": "Add an active target role for gap analysis.",
                "completed": False,
            },
            {
                "step_id": "ADD_SKILLS_OR_RESUME",
                "label": "Add skills/claims or parse a resume",
                "description": "Add skills or claims, or complete a resume parse.",
                "completed": False,
            },
        ],
    }
    assert body["optional_setup"] == {
        "has_preferred_locations": False,
        "has_graduation_year": False,
        "has_resume": False,
        "has_archived_resumes_only": False,
        "latest_resume_status": None,
        "latest_parse_status": None,
        "has_ready_resume_parse": False,
        "parse_failure_message": None,
        "has_evidence_source": False,
        "has_available_evidence_source": False,
    }
    assert body["ongoing_preparation"] == {
        "has_study_plan": False,
        "has_active_study_plan": False,
        "has_practice_activity": False,
        "has_assessment_activity": False,
    }

    # Verify CandidateProfile was NOT fabricated
    assert (
        db.query(CandidateProfile)
        .filter(CandidateProfile.user_id == user.id)
        .one_or_none()
        is None
    )


def test_onboarding_status_sequential_progression_and_inactive_target(
    client: TestClient, db: Session
) -> None:
    user = _create_user(db, "progress")
    profile = CandidateProfile(user_id=user.id)
    db.add(profile)
    db.commit()
    db.refresh(profile)

    # Empty profile -> SELECT_DISCIPLINE
    r1 = client.get(
        "/api/v1/candidate-profile/onboarding-status",
        headers=_auth_headers(user),
    )
    assert r1.status_code == 200
    assert r1.json()["required_onboarding"]["has_profile"] is True
    assert r1.json()["required_onboarding"]["next_required_step"] == "SELECT_DISCIPLINE"

    # Add discipline + inactive historical target -> still SELECT_TARGET
    disc = _create_discipline(db)
    db.add(
        CandidateDiscipline(
            candidate_profile_id=profile.id,
            discipline_id=disc.id,
            is_primary=True,
        )
    )
    db.add(
        CandidateTarget(
            candidate_profile_id=profile.id,
            role_title="Old Role",
            is_active=False,
        )
    )
    db.commit()

    r2 = client.get(
        "/api/v1/candidate-profile/onboarding-status",
        headers=_auth_headers(user),
    )
    assert r2.status_code == 200
    assert r2.json()["required_onboarding"]["has_discipline"] is True
    assert r2.json()["required_onboarding"]["has_active_target"] is False
    assert r2.json()["required_onboarding"]["next_required_step"] == "SELECT_TARGET"

    # Add active target -> ADD_SKILLS_OR_RESUME
    db.add(
        CandidateTarget(
            candidate_profile_id=profile.id,
            role_title="Backend Engineer",
            is_active=True,
        )
    )
    db.commit()

    r3 = client.get(
        "/api/v1/candidate-profile/onboarding-status",
        headers=_auth_headers(user),
    )
    assert r3.status_code == 200
    assert r3.json()["required_onboarding"]["has_active_target"] is True
    assert (
        r3.json()["required_onboarding"]["next_required_step"] == "ADD_SKILLS_OR_RESUME"
    )
    assert r3.json()["required_onboarding"]["is_onboarding_complete"] is False


def test_step4_variants_skill_claim_and_ready_parse(
    client: TestClient, db: Session
) -> None:
    disc = _create_discipline(db)
    skill = _create_skill(db)

    def _setup_through_target(prefix: str) -> User:
        u = _create_user(db, prefix)
        p = CandidateProfile(user_id=u.id)
        db.add(p)
        db.flush()
        db.add(
            CandidateDiscipline(
                candidate_profile_id=p.id, discipline_id=disc.id, is_primary=True
            )
        )
        db.add(
            CandidateTarget(candidate_profile_id=p.id, role_title="SWE", is_active=True)
        )
        db.commit()
        return u

    # 1. Skill alone
    u_skill = _setup_through_target("via-skill")
    db.add(CandidateSkill(user_id=u_skill.id, skill_id=skill.id))
    db.commit()
    res_skill = client.get(
        "/api/v1/candidate-profile/onboarding-status",
        headers=_auth_headers(u_skill),
    ).json()
    assert res_skill["required_onboarding"]["is_onboarding_complete"] is True
    assert res_skill["required_onboarding"]["next_required_step"] == "COMPLETE"

    # 2. User-declared claim alone
    u_claim = _setup_through_target("via-claim")
    db.add(
        CandidateClaim(
            user_id=u_claim.id,
            claim_type=ClaimType.SKILL,
            claim_text="Built distributed queues",
            origin=ClaimOrigin.USER_DECLARED,
        )
    )
    db.commit()
    res_claim = client.get(
        "/api/v1/candidate-profile/onboarding-status",
        headers=_auth_headers(u_claim),
    ).json()
    assert res_claim["required_onboarding"]["is_onboarding_complete"] is True

    # 3. READY resume parse alone
    u_parse = _setup_through_target("via-parse")
    resume = Resume(
        user_id=u_parse.id,
        original_filename="cv.pdf",
        storage_key=f"resumes/{uuid.uuid4().hex}.pdf",
        mime_type="application/pdf",
        file_size=1024,
        version=1,
        status=ResumeStatus.UPLOADED,
    )
    db.add(resume)
    db.flush()
    db.add(
        ResumeParse(
            resume_id=resume.id,
            resume_version=1,
            parser_version="1.0",
            schema_version="1.0",
            status=ParseStatus.READY,
            canonical_data={},
        )
    )
    db.commit()
    res_parse = client.get(
        "/api/v1/candidate-profile/onboarding-status",
        headers=_auth_headers(u_parse),
    ).json()
    assert res_parse["required_onboarding"]["is_onboarding_complete"] is True
    assert res_parse["optional_setup"]["has_ready_resume_parse"] is True


def test_failed_and_processing_parses_do_not_complete_step4_and_sanitize_errors(
    client: TestClient, db: Session
) -> None:
    user = _create_user(db, "failed-parse")
    disc = _create_discipline(db)
    profile = CandidateProfile(user_id=user.id)
    db.add(profile)
    db.flush()
    db.add(
        CandidateDiscipline(
            candidate_profile_id=profile.id, discipline_id=disc.id, is_primary=True
        )
    )
    db.add(
        CandidateTarget(
            candidate_profile_id=profile.id, role_title="SWE", is_active=True
        )
    )

    resume = Resume(
        user_id=user.id,
        original_filename="broken.pdf",
        storage_key=f"resumes/{uuid.uuid4().hex}.pdf",
        mime_type="application/pdf",
        file_size=512,
        version=1,
        status=ResumeStatus.UPLOADED,
    )
    db.add(resume)
    db.flush()

    secret_trace = "INTERNAL_DB_PATH_LEAK_C:/secrets/file.pdf"
    db.add(
        ResumeParse(
            resume_id=resume.id,
            resume_version=1,
            parser_version="1.0",
            schema_version="1.0",
            status=ParseStatus.FAILED,
            error_message=secret_trace,
        )
    )
    db.commit()

    resp = client.get(
        "/api/v1/candidate-profile/onboarding-status",
        headers=_auth_headers(user),
    )
    assert resp.status_code == 200
    assert secret_trace not in resp.text
    body = resp.json()
    assert body["required_onboarding"]["has_skills_claims_or_ready_resume"] is False
    assert body["required_onboarding"]["is_onboarding_complete"] is False
    assert body["optional_setup"]["latest_parse_status"] == "FAILED"
    assert body["optional_setup"]["has_ready_resume_parse"] is False
    assert (
        body["optional_setup"]["parse_failure_message"]
        == SANITIZED_PARSE_FAILURE_MESSAGE
    )

    # Newer PROCESSING parse on same resume
    db.add(
        ResumeParse(
            resume_id=resume.id,
            resume_version=1,
            parser_version="1.1",
            schema_version="1.0",
            status=ParseStatus.PROCESSING,
            created_at=datetime.now(UTC) + timedelta(seconds=5),
        )
    )
    db.commit()

    resp_proc = client.get(
        "/api/v1/candidate-profile/onboarding-status",
        headers=_auth_headers(user),
    ).json()
    assert (
        resp_proc["required_onboarding"]["has_skills_claims_or_ready_resume"] is False
    )
    assert resp_proc["optional_setup"]["latest_parse_status"] == "PROCESSING"
    assert resp_proc["optional_setup"]["parse_failure_message"] is None


def test_multiple_resumes_and_archived_resume_behavior(
    client: TestClient, db: Session
) -> None:
    user = _create_user(db, "multi-resume")
    skill = _create_skill(db)

    # v1 non-archived with READY parse
    r1 = Resume(
        user_id=user.id,
        original_filename="v1.pdf",
        storage_key=f"resumes/{uuid.uuid4().hex}.pdf",
        mime_type="application/pdf",
        file_size=1000,
        version=1,
        status=ResumeStatus.READY,
    )
    db.add(r1)
    db.flush()
    p1 = ResumeParse(
        resume_id=r1.id,
        resume_version=1,
        parser_version="1.0",
        schema_version="1.0",
        status=ParseStatus.READY,
        canonical_data={},
    )
    db.add(p1)
    db.flush()

    # v2 non-archived with FAILED latest parse
    r2 = Resume(
        user_id=user.id,
        original_filename="v2.pdf",
        storage_key=f"resumes/{uuid.uuid4().hex}.pdf",
        mime_type="application/pdf",
        file_size=1200,
        version=2,
        status=ResumeStatus.UPLOADED,
    )
    db.add(r2)
    db.flush()
    db.add(
        ResumeParse(
            resume_id=r2.id,
            resume_version=2,
            parser_version="1.0",
            schema_version="1.0",
            status=ParseStatus.FAILED,
            error_message="Bad PDF",
        )
    )
    db.commit()

    body = client.get(
        "/api/v1/candidate-profile/onboarding-status",
        headers=_auth_headers(user),
    ).json()
    assert body["optional_setup"]["has_resume"] is True
    assert body["optional_setup"]["has_archived_resumes_only"] is False
    assert body["optional_setup"]["latest_resume_status"] == "UPLOADED"
    assert body["optional_setup"]["latest_parse_status"] == "FAILED"
    assert body["optional_setup"]["has_ready_resume_parse"] is True
    assert (
        body["optional_setup"]["parse_failure_message"]
        == SANITIZED_PARSE_FAILURE_MESSAGE
    )

    # Archive both resumes; add a CandidateSkill -> archived resumes do not count
    # toward has_resume/has_ready_resume_parse, but CandidateSkill remains valid.
    r1.status = ResumeStatus.ARCHIVED
    r2.status = ResumeStatus.ARCHIVED
    db.add(CandidateSkill(user_id=user.id, skill_id=skill.id))
    db.commit()

    archived_body = client.get(
        "/api/v1/candidate-profile/onboarding-status",
        headers=_auth_headers(user),
    ).json()
    assert archived_body["optional_setup"]["has_resume"] is False
    assert archived_body["optional_setup"]["has_archived_resumes_only"] is True
    assert archived_body["optional_setup"]["latest_resume_status"] is None
    assert archived_body["optional_setup"]["latest_parse_status"] is None
    assert archived_body["optional_setup"]["has_ready_resume_parse"] is False
    assert (
        archived_body["required_onboarding"]["has_skills_claims_or_ready_resume"]
        is True
    )


def test_optional_setup_ongoing_preparation_and_cross_user_isolation(
    client: TestClient, db: Session
) -> None:
    user = _create_user(db, "primary")
    other = _create_user(db, "other")
    disc = _create_discipline(db)
    skill = _create_skill(db)

    # Give `other` a complete profile, active target, study plan, practice, assessment
    other_profile = CandidateProfile(
        user_id=other.id,
        preferred_locations=["Remote"],
        graduation_year=2025,
    )
    db.add(other_profile)
    db.flush()
    db.add(
        CandidateDiscipline(
            candidate_profile_id=other_profile.id,
            discipline_id=disc.id,
            is_primary=True,
        )
    )
    db.add(
        CandidateTarget(
            candidate_profile_id=other_profile.id,
            role_title="Other Role",
            is_active=True,
        )
    )
    db.add(CandidateSkill(user_id=other.id, skill_id=skill.id))
    db.add(
        EvidenceSource(
            user_id=other.id,
            source_type=EvidenceSourceType.GITHUB_PROFILE,
            source_uri="https://github.com/other-user",
            access_mode=AccessMode.PUBLIC,
            access_status=EvidenceSourceStatus.AVAILABLE,
        )
    )
    db.add(
        StudyPlan(
            candidate_profile_id=other_profile.id,
            title="Other Plan",
            status=StudyPlanStatus.ACTIVE,
        )
    )
    db.add(
        PracticeSession(
            user_id=other.id,
            status=PracticeSessionStatus.ACTIVE,
        )
    )
    defn = AssessmentDefinition(
        identifier=f"assess-{uuid.uuid4().hex[:8]}",
        version=1,
        title="Backend Assessment",
        description="Test",
        assessment_type=AssessmentType.PRACTICAL_CODING,
        difficulty=AssessmentDifficulty.INTERMEDIATE,
        status=AssessmentStatus.PUBLISHED,
    )
    db.add(defn)
    db.flush()
    db.add(
        AssessmentAttempt(
            user_id=other.id,
            assessment_definition_id=defn.id,
            attempt_number=1,
            status=AttemptStatus.INITIALIZED,
        )
    )
    db.commit()

    # `user` has NO profile yet, only optional NOT_CHECKED evidence, practice, and assessment
    db.add(
        EvidenceSource(
            user_id=user.id,
            source_type=EvidenceSourceType.GITHUB_PROFILE,
            source_uri="https://github.com/primary-user",
            access_mode=AccessMode.PUBLIC,
            access_status=EvidenceSourceStatus.NOT_CHECKED,
        )
    )
    db.add(
        PracticeSession(
            user_id=user.id,
            status=PracticeSessionStatus.COMPLETED,
        )
    )
    db.commit()

    res_user = client.get(
        "/api/v1/candidate-profile/onboarding-status",
        headers=_auth_headers(user),
    ).json()
    assert res_user["required_onboarding"]["has_profile"] is False
    assert res_user["required_onboarding"]["is_onboarding_complete"] is False
    assert res_user["optional_setup"]["has_evidence_source"] is True
    assert res_user["optional_setup"]["has_available_evidence_source"] is False
    assert res_user["ongoing_preparation"]["has_study_plan"] is False
    assert res_user["ongoing_preparation"]["has_active_study_plan"] is False
    assert res_user["ongoing_preparation"]["has_practice_activity"] is True
    assert res_user["ongoing_preparation"]["has_assessment_activity"] is False

    # Now give `user` a profile with paused study plan + locations + grad year
    user_profile = CandidateProfile(
        user_id=user.id,
        preferred_locations=["San Francisco"],
        graduation_year=2026,
    )
    db.add(user_profile)
    db.flush()
    db.add(
        StudyPlan(
            candidate_profile_id=user_profile.id,
            title="Paused Plan",
            status=StudyPlanStatus.PAUSED,
        )
    )
    db.commit()

    res_user2 = client.get(
        "/api/v1/candidate-profile/onboarding-status",
        headers=_auth_headers(user),
    ).json()
    assert res_user2["optional_setup"]["has_preferred_locations"] is True
    assert res_user2["optional_setup"]["has_graduation_year"] is True
    assert res_user2["ongoing_preparation"]["has_study_plan"] is True
    assert res_user2["ongoing_preparation"]["has_active_study_plan"] is False
    # Ongoing preparation does not complete required onboarding
    assert res_user2["required_onboarding"]["is_onboarding_complete"] is False


def test_onboarding_status_bounded_query_count_and_read_only(db: Session) -> None:
    user = _create_user(db, "perf")
    disc = _create_discipline(db)
    profile = CandidateProfile(user_id=user.id)
    db.add(profile)
    db.flush()
    db.add(
        CandidateDiscipline(
            candidate_profile_id=profile.id, discipline_id=disc.id, is_primary=True
        )
    )
    db.add(
        CandidateTarget(
            candidate_profile_id=profile.id, role_title="SWE", is_active=True
        )
    )

    # Seed 10 skills, 10 claims, 5 resumes with parses
    for idx in range(10):
        skill = _create_skill(db)
        db.add(CandidateSkill(user_id=user.id, skill_id=skill.id))
        db.add(
            CandidateClaim(
                user_id=user.id,
                claim_type=ClaimType.SKILL,
                claim_text=f"Claim {idx}",
                origin=ClaimOrigin.USER_DECLARED,
            )
        )
    for ver in range(1, 6):
        r = Resume(
            user_id=user.id,
            original_filename=f"r{ver}.pdf",
            storage_key=f"resumes/{uuid.uuid4().hex}.pdf",
            mime_type="application/pdf",
            file_size=500,
            version=ver,
            status=ResumeStatus.READY,
        )
        db.add(r)
        db.flush()
        db.add(
            ResumeParse(
                resume_id=r.id,
                resume_version=ver,
                parser_version="1.0",
                schema_version="1.0",
                status=ParseStatus.READY,
                canonical_data={},
            )
        )
    db.commit()
    db.refresh(user)

    service = CandidateOnboardingStatusService(db)
    with _capture_sql(db) as statements:
        result = service.get_onboarding_status(user)

    assert result.required_onboarding.is_onboarding_complete is True
    assert len(statements) <= 5
    for stmt in statements:
        normalized = stmt.lstrip().upper()
        assert not normalized.startswith(("INSERT", "UPDATE", "DELETE"))


def test_onboarding_status_postgres_parity(postgres_url: str) -> None:
    harness = PostgresSchemaHarness(postgres_url, schema_prefix="test_onb_")
    harness.setup(use_alembic=True)
    try:
        assert harness.test_engine is not None
        pg_session_local = sessionmaker(bind=harness.test_engine)
        with pg_session_local() as pg_db:
            user = _create_user(pg_db, "pg-onb")
            disc = _create_discipline(pg_db)
            skill = _create_skill(pg_db)

            service = CandidateOnboardingStatusService(pg_db)
            initial = service.get_onboarding_status(user)
            assert initial.required_onboarding.is_onboarding_complete is False
            assert initial.required_onboarding.next_required_step == "CREATE_PROFILE"

            profile = CandidateProfile(
                user_id=user.id, preferred_locations=["Remote"], graduation_year=2026
            )
            pg_db.add(profile)
            pg_db.flush()
            pg_db.add(
                CandidateDiscipline(
                    candidate_profile_id=profile.id,
                    discipline_id=disc.id,
                    is_primary=True,
                )
            )
            pg_db.add(
                CandidateTarget(
                    candidate_profile_id=profile.id,
                    role_title="Platform Engineer",
                    is_active=True,
                )
            )
            pg_db.add(CandidateSkill(user_id=user.id, skill_id=skill.id))
            pg_db.commit()

            with _capture_sql(pg_db) as statements:
                completed = service.get_onboarding_status(user)

            assert completed.required_onboarding.is_onboarding_complete is True
            assert completed.required_onboarding.next_required_step == "COMPLETE"
            assert completed.optional_setup.has_preferred_locations is True
            assert completed.optional_setup.has_graduation_year is True
            assert len(statements) <= 5
    finally:
        harness.teardown()
