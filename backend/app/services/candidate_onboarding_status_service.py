from sqlalchemy import exists, select
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt
from app.models.candidate_claim import CandidateClaim
from app.models.candidate_discipline import CandidateDiscipline
from app.models.candidate_skill import CandidateSkill
from app.models.candidate_target import CandidateTarget
from app.models.evidence_source import EvidenceSource, EvidenceSourceStatus
from app.models.practice import PracticeSession
from app.models.resume import Resume, ResumeStatus
from app.models.resume_parse import ParseStatus, ResumeParse
from app.models.study_plan import StudyPlan, StudyPlanStatus
from app.models.user import User
from app.repositories.candidate_profile import CandidateProfileRepository
from app.schemas.candidate_profile import (
    CandidateOnboardingStatusResponse,
    NextOnboardingStep,
    OnboardingStepId,
    OnboardingStepStatus,
    OngoingPreparationStatus,
    OptionalSetupStatus,
    RequiredOnboardingStatus,
)

SANITIZED_PARSE_FAILURE_MESSAGE = (
    "Latest resume parse failed. Please retry parsing or upload a new resume."
)

_STEP_DEFINITIONS: tuple[tuple[OnboardingStepId, str, str], ...] = (
    (
        "CREATE_PROFILE",
        "Create candidate profile",
        "Create your candidate placement profile.",
    ),
    (
        "SELECT_DISCIPLINE",
        "Select engineering discipline",
        "Choose at least one engineering discipline.",
    ),
    (
        "SELECT_TARGET",
        "Set active target role",
        "Add an active target role for gap analysis.",
    ),
    (
        "ADD_SKILLS_OR_RESUME",
        "Add skills/claims or parse a resume",
        "Add skills or claims, or complete a resume parse.",
    ),
)


class CandidateOnboardingStatusService:
    """
    Read-only service computing unified candidate onboarding status from
    existing authoritative tables using bounded, user-scoped queries.
    """

    def __init__(self, db: Session):
        self.db = db
        self.profile_repo = CandidateProfileRepository(db)

    def get_onboarding_status(self, user: User) -> CandidateOnboardingStatusResponse:
        """Compute required, optional, and ongoing preparation status for user."""
        profile = self.profile_repo.get_by_user_id(user.id)

        user_flags_stmt = select(
            exists(select(1).where(CandidateSkill.user_id == user.id)).label(
                "has_skill"
            ),
            exists(select(1).where(CandidateClaim.user_id == user.id)).label(
                "has_claim"
            ),
            exists(
                select(1)
                .select_from(ResumeParse)
                .join(Resume, Resume.id == ResumeParse.resume_id)
                .where(
                    Resume.user_id == user.id,
                    Resume.status != ResumeStatus.ARCHIVED,
                    ResumeParse.status == ParseStatus.READY,
                )
            ).label("has_ready_resume_parse"),
            exists(select(1).where(Resume.user_id == user.id)).label("has_any_resume"),
            exists(select(1).where(EvidenceSource.user_id == user.id)).label(
                "has_evidence_source"
            ),
            exists(
                select(1).where(
                    EvidenceSource.user_id == user.id,
                    EvidenceSource.access_status == EvidenceSourceStatus.AVAILABLE,
                )
            ).label("has_available_evidence_source"),
            exists(select(1).where(PracticeSession.user_id == user.id)).label(
                "has_practice_activity"
            ),
            exists(select(1).where(AssessmentAttempt.user_id == user.id)).label(
                "has_assessment_activity"
            ),
        )
        user_flags = self.db.execute(user_flags_stmt).one()

        latest_resume_stmt = (
            select(Resume.id, Resume.status)
            .where(
                Resume.user_id == user.id,
                Resume.status != ResumeStatus.ARCHIVED,
            )
            .order_by(Resume.version.desc(), Resume.id.desc())
            .limit(1)
        )
        latest_resume_row = self.db.execute(latest_resume_stmt).first()

        latest_resume_status: ResumeStatus | None = None
        latest_parse_status: ParseStatus | None = None
        if latest_resume_row is not None:
            latest_resume_id, latest_resume_status = latest_resume_row
            latest_parse_stmt = (
                select(ResumeParse.status)
                .where(ResumeParse.resume_id == latest_resume_id)
                .order_by(ResumeParse.created_at.desc(), ResumeParse.id.desc())
                .limit(1)
            )
            latest_parse_status = self.db.execute(
                latest_parse_stmt
            ).scalar_one_or_none()

        has_discipline = False
        has_active_target = False
        has_study_plan = False
        has_active_study_plan = False

        if profile is not None:
            profile_flags_stmt = select(
                exists(
                    select(1).where(
                        CandidateDiscipline.candidate_profile_id == profile.id
                    )
                ).label("has_discipline"),
                exists(
                    select(1).where(
                        CandidateTarget.candidate_profile_id == profile.id,
                        CandidateTarget.is_active.is_(True),
                    )
                ).label("has_active_target"),
                exists(
                    select(1).where(StudyPlan.candidate_profile_id == profile.id)
                ).label("has_study_plan"),
                exists(
                    select(1).where(
                        StudyPlan.candidate_profile_id == profile.id,
                        StudyPlan.status == StudyPlanStatus.ACTIVE,
                    )
                ).label("has_active_study_plan"),
            )
            profile_flags = self.db.execute(profile_flags_stmt).one()
            has_discipline = bool(profile_flags.has_discipline)
            has_active_target = bool(profile_flags.has_active_target)
            has_study_plan = bool(profile_flags.has_study_plan)
            has_active_study_plan = bool(profile_flags.has_active_study_plan)

        has_profile = profile is not None
        has_ready_resume_parse = bool(user_flags.has_ready_resume_parse)
        has_skills_claims_or_ready_resume = bool(
            user_flags.has_skill or user_flags.has_claim or has_ready_resume_parse
        )

        step_completion = {
            "CREATE_PROFILE": has_profile,
            "SELECT_DISCIPLINE": has_discipline,
            "SELECT_TARGET": has_active_target,
            "ADD_SKILLS_OR_RESUME": has_skills_claims_or_ready_resume,
        }

        steps = [
            OnboardingStepStatus(
                step_id=step_id,
                label=label,
                description=description,
                completed=step_completion[step_id],
            )
            for step_id, label, description in _STEP_DEFINITIONS
        ]

        next_required_step: NextOnboardingStep = "COMPLETE"
        for step in steps:
            if not step.completed:
                next_required_step = step.step_id
                break

        is_onboarding_complete = next_required_step == "COMPLETE"

        has_resume = latest_resume_row is not None
        has_archived_resumes_only = bool(user_flags.has_any_resume) and not has_resume
        parse_failure_message = (
            SANITIZED_PARSE_FAILURE_MESSAGE
            if latest_parse_status == ParseStatus.FAILED
            else None
        )

        return CandidateOnboardingStatusResponse(
            required_onboarding=RequiredOnboardingStatus(
                has_profile=has_profile,
                has_discipline=has_discipline,
                has_active_target=has_active_target,
                has_skills_claims_or_ready_resume=has_skills_claims_or_ready_resume,
                is_onboarding_complete=is_onboarding_complete,
                next_required_step=next_required_step,
                steps=steps,
            ),
            optional_setup=OptionalSetupStatus(
                has_preferred_locations=bool(
                    profile is not None and profile.preferred_locations
                ),
                has_graduation_year=bool(
                    profile is not None and profile.graduation_year is not None
                ),
                has_resume=has_resume,
                has_archived_resumes_only=has_archived_resumes_only,
                latest_resume_status=latest_resume_status,
                latest_parse_status=latest_parse_status,
                has_ready_resume_parse=has_ready_resume_parse,
                parse_failure_message=parse_failure_message,
                has_evidence_source=bool(user_flags.has_evidence_source),
                has_available_evidence_source=bool(
                    user_flags.has_available_evidence_source
                ),
            ),
            ongoing_preparation=OngoingPreparationStatus(
                has_study_plan=has_study_plan,
                has_active_study_plan=has_active_study_plan,
                has_practice_activity=bool(user_flags.has_practice_activity),
                has_assessment_activity=bool(user_flags.has_assessment_activity),
            ),
        )
