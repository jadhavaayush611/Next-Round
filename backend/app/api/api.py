from fastapi import APIRouter

from app.api.endpoints import (
    assessment_attempts,
    assessments,
    assessments_authoring,
    auth,
    candidate_claims,
    candidate_disciplines,
    candidate_profiles,
    candidate_skills,
    candidate_targets,
    competencies,
    evidence_sources,
    learning,
    learning_authoring,
    practice,
    practice_analytics,
    practice_authoring,
    preparation,
    resumes,
    reviews,
    skills,
    study_plans,
    taxonomy,
    taxonomy_authoring,
    users,
)

api_router = APIRouter()

# Include endpoint sub-routers
api_router.include_router(auth.router, prefix="/auth", tags=["authentication"])
api_router.include_router(users.router, prefix="/users", tags=["users"])
api_router.include_router(resumes.router, prefix="/resumes", tags=["resumes"])

# Candidate Intelligence Vertical Slice
api_router.include_router(
    candidate_profiles.router, prefix="/candidate-profile", tags=["candidate-profile"]
)
api_router.include_router(
    candidate_profiles.router,
    prefix="/candidate-profiles",
    tags=["candidate-profile"],
    include_in_schema=False,
)
api_router.include_router(
    candidate_targets.router, prefix="/candidate-targets", tags=["candidate-targets"]
)
api_router.include_router(
    candidate_targets.router,
    prefix="/candidate/targets",
    tags=["candidate-targets"],
    include_in_schema=False,
)
api_router.include_router(
    candidate_targets.router,
    prefix="/candidate-profile/targets",
    tags=["candidate-targets"],
    include_in_schema=False,
)
api_router.include_router(
    candidate_claims.router, prefix="/candidate-claims", tags=["candidate-claims"]
)
api_router.include_router(
    candidate_claims.router,
    prefix="/candidate-profile/claims",
    tags=["candidate-claims"],
    include_in_schema=False,
)
api_router.include_router(
    candidate_skills.router, prefix="/candidate-skills", tags=["candidate-skills"]
)
api_router.include_router(
    candidate_skills.router,
    prefix="/candidate-profile/skills",
    tags=["candidate-skills"],
    include_in_schema=False,
)

# Evidence Source Foundation
api_router.include_router(
    evidence_sources.router, prefix="/evidence-sources", tags=["evidence-sources"]
)

# Assessment Authoring (Mounted BEFORE assessments to prevent route shadowing)
api_router.include_router(
    assessments_authoring.router,
    prefix="/assessments/authoring",
    tags=["assessments-authoring"],
)

# Assessment Attempt Foundation (Mounted BEFORE assessments to prevent route shadowing)
api_router.include_router(
    assessment_attempts.router, prefix="/assessments", tags=["assessment-attempts"]
)

# Assessment Catalog Foundation
api_router.include_router(
    assessments.router, prefix="/assessments", tags=["assessments"]
)

# Manual Review Foundation
api_router.include_router(reviews.router, prefix="/reviews", tags=["reviews"])

# Multi-Discipline Taxonomy Foundation (Phase 6.2 & Phase 7.2C Authoring)
api_router.include_router(
    taxonomy_authoring.router,
    prefix="/taxonomy/authoring",
    tags=["taxonomy-authoring"],
)
api_router.include_router(taxonomy.router, prefix="/taxonomy", tags=["taxonomy"])
api_router.include_router(
    candidate_disciplines.router,
    prefix="/candidate-profile/disciplines",
    tags=["candidate-disciplines"],
)

# Hybrid Learning Content Catalog (Phase 6.3)
api_router.include_router(
    learning_authoring.router,
    prefix="/learning/authoring",
    tags=["learning-authoring"],
)
api_router.include_router(
    learning.router,
    prefix="/learning",
    tags=["learning"],
)

# Candidate Practice Engine (Phase 6.4 & 6.5)
api_router.include_router(
    practice_analytics.router,
    prefix="/practice/analytics",
    tags=["practice-analytics"],
)
api_router.include_router(
    practice_authoring.router,
    prefix="/practice/authoring",
    tags=["practice-authoring"],
)
api_router.include_router(
    practice.router,
    prefix="/practice",
    tags=["practice"],
)

# Personalized Preparation Recommendations (Phase 6.6)
api_router.include_router(
    preparation.router,
    prefix="/preparation",
    tags=["preparation"],
)

# Candidate Study Planning (Phase 6.7.3)
api_router.include_router(
    study_plans.router,
    prefix="/study-plans",
    tags=["study-plans"],
)

# Competency Authoring (Phase 6.8 Stage 5.2)
api_router.include_router(
    competencies.router,
    prefix="/competencies",
    tags=["competencies"],
)

# Skills Catalog Authoring (Phase 7.2B)
api_router.include_router(
    skills.router,
    prefix="/skills",
    tags=["skills"],
)
