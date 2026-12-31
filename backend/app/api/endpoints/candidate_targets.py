import uuid

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.dependencies.auth import get_current_user
from app.models.role_requirement import (
    RequirementImportance,
    RequirementSourceType,
    RequirementType,
)
from app.models.user import User
from app.schemas.candidate_target import (
    CandidateTargetCreate,
    CandidateTargetResponse,
    CandidateTargetUpdate,
)
from app.schemas.recommendation import GapCategory, TargetRecommendationsReport
from app.schemas.role_gap_analysis import RoleGapAnalysisReport
from app.schemas.role_requirement import (
    RoleRequirementBulkConfirmRequest,
    RoleRequirementBulkConfirmResponse,
    RoleRequirementCreate,
    RoleRequirementPreviewResponse,
    RoleRequirementResponse,
)
from app.services.candidate_service import CandidateService
from app.services.recommendation_service import RecommendationService
from app.services.role_gap_analysis_service import RoleGapAnalysisService
from app.services.role_requirement_service import RoleRequirementService

router = APIRouter()


@router.post(
    "",
    response_model=CandidateTargetResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create candidate target",
    description="Creates a new target role/company configuration. If marked active, automatically deactivates prior targets to preserve historical context.",
)
def create_candidate_target(
    target_in: CandidateTargetCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CandidateTargetResponse:
    """Create a new candidate target for the authenticated candidate."""
    service = CandidateService(db)
    return service.create_target(current_user, target_in)


@router.get(
    "",
    response_model=list[CandidateTargetResponse],
    status_code=status.HTTP_200_OK,
    summary="List candidate targets",
    description="Lists all current and historical targets configured for the authenticated candidate.",
)
def list_candidate_targets(
    active_only: bool = Query(
        default=False, description="Filter for active target only"
    ),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[CandidateTargetResponse]:
    """List targets for the authenticated candidate."""
    service = CandidateService(db)
    return service.list_targets(current_user, active_only=active_only)


@router.get(
    "/active",
    response_model=CandidateTargetResponse,
    status_code=status.HTTP_200_OK,
    summary="Get active candidate target",
    description="Retrieves the currently active target configuration for the candidate.",
)
def get_active_candidate_target(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CandidateTargetResponse:
    """Fetch the single active target for the authenticated candidate."""
    service = CandidateService(db)
    return service.get_active_target(current_user)


@router.get(
    "/{target_id}",
    response_model=CandidateTargetResponse,
    status_code=status.HTTP_200_OK,
    summary="Get candidate target",
    description="Retrieves a specific candidate target by ID, enforcing ownership.",
)
def get_candidate_target(
    target_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CandidateTargetResponse:
    """Fetch candidate target by ID."""
    service = CandidateService(db)
    return service.get_target(current_user, target_id)


@router.patch(
    "/{target_id}",
    response_model=CandidateTargetResponse,
    status_code=status.HTTP_200_OK,
    summary="Update candidate target",
    description="Partially updates role_title, company, and job_description on a candidate target without changing activation state or existing role requirements.",
)
def update_candidate_target(
    target_id: uuid.UUID,
    target_in: CandidateTargetUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CandidateTargetResponse:
    """Partially update editable fields of a candidate target."""
    service = CandidateService(db)
    return service.update_target(current_user, target_id, target_in)


@router.patch(
    "/{target_id}/activate",
    response_model=CandidateTargetResponse,
    status_code=status.HTTP_200_OK,
    summary="Activate candidate target",
    description="Activates a historical target and deactivates any other active target.",
)
def activate_candidate_target(
    target_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CandidateTargetResponse:
    """Activate target by ID."""
    service = CandidateService(db)
    return service.activate_target(current_user, target_id)


@router.patch(
    "/{target_id}/deactivate",
    response_model=CandidateTargetResponse,
    status_code=status.HTTP_200_OK,
    summary="Deactivate candidate target",
    description="Deactivates a candidate target, leaving the profile with no active target.",
)
def deactivate_candidate_target(
    target_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CandidateTargetResponse:
    """Deactivate target by ID."""
    service = CandidateService(db)
    return service.deactivate_target(current_user, target_id)


# =============================================================================
# Role Requirement Operations
# =============================================================================


@router.post(
    "/{target_id}/requirements",
    response_model=RoleRequirementResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create role requirement for target",
    description="Creates a skill or qualification requirement tied to a specific candidate target.",
)
def create_target_requirement(
    target_id: uuid.UUID,
    requirement_in: RoleRequirementCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RoleRequirementResponse:
    """Create a role requirement for the specified target, enforcing candidate ownership."""
    service = RoleRequirementService(db)
    return service.create_requirement(current_user, target_id, requirement_in)


@router.get(
    "/{target_id}/requirements",
    response_model=list[RoleRequirementResponse],
    status_code=status.HTTP_200_OK,
    summary="List role requirements for target",
    description="Lists all role requirements configured for a specific candidate target.",
)
def list_target_requirements(
    target_id: uuid.UUID,
    requirement_type: RequirementType | None = Query(
        default=None, description="Filter by requirement type"
    ),
    importance: RequirementImportance | None = Query(
        default=None, description="Filter by requirement importance"
    ),
    source_type: RequirementSourceType | None = Query(
        default=None, description="Filter by source type"
    ),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[RoleRequirementResponse]:
    """List role requirements for the specified target, enforcing candidate ownership."""
    service = RoleRequirementService(db)
    return service.list_requirements(
        current_user,
        target_id,
        requirement_type=requirement_type,
        importance=importance,
        source_type=source_type,
    )


@router.post(
    "/{target_id}/requirements/preview",
    response_model=RoleRequirementPreviewResponse,
    status_code=status.HTTP_200_OK,
    summary="Preview parsed role requirements",
    description="Parses the job description on the candidate target into structured requirement candidates without persistence side effects.",
)
def preview_target_requirements(
    target_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RoleRequirementPreviewResponse:
    """Preview parsed role requirements for a candidate target without persisting."""
    service = RoleRequirementService(db)
    return service.preview_requirements(current_user, target_id)


@router.get(
    "/{target_id}/requirements/preview",
    response_model=RoleRequirementPreviewResponse,
    status_code=status.HTTP_200_OK,
    summary="Preview parsed role requirements (GET)",
    description="Idempotent retrieval of parsed role requirements for a candidate target.",
)
def get_preview_target_requirements(
    target_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RoleRequirementPreviewResponse:
    """Idempotent retrieval of parsed role requirements for a candidate target."""
    service = RoleRequirementService(db)
    return service.preview_requirements(current_user, target_id)


@router.post(
    "/{target_id}/requirements/confirm",
    response_model=RoleRequirementBulkConfirmResponse,
    status_code=status.HTTP_200_OK,
    summary="Confirm and persist parsed role requirements",
    description="Atomically materializes candidate-reviewed role requirements for a target, deduplicating equivalent entries and rejecting conflicting skill mappings.",
)
def confirm_target_requirements(
    target_id: uuid.UUID,
    payload: RoleRequirementBulkConfirmRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RoleRequirementBulkConfirmResponse:
    """Bulk confirm candidate-reviewed role requirements for a target."""
    service = RoleRequirementService(db)
    return service.confirm_requirements(current_user, target_id, payload)


@router.get(
    "/{target_id}/gap-analysis",
    response_model=RoleGapAnalysisReport,
    status_code=status.HTTP_200_OK,
    summary="Run evidence-based role gap analysis",
    description="Analyzes candidate target role requirements against candidate skills, claims, evidence, and verification records without mutating data or computing artificial scores.",
)
def get_target_gap_analysis(
    target_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RoleGapAnalysisReport:
    """Perform deterministic, read-only role-gap analysis for a candidate target."""
    service = RoleGapAnalysisService(db)
    return service.analyze_target_gaps(current_user, target_id)


@router.get(
    "/{target_id}/recommendations",
    response_model=TargetRecommendationsReport,
    status_code=status.HTTP_200_OK,
    summary="Get deterministic target recommendations",
    description=(
        "Generates deterministic, requirement-scoped recommendations for a candidate "
        "target without mutating data or computing readiness scores. "
        "`total_recommendations` and summary maps reflect the complete target "
        "recommendation population prior to filtering and pagination."
    ),
)
def get_target_recommendations(
    target_id: uuid.UUID,
    gap_category: GapCategory | None = Query(
        default=None, description="Filter recommendations by gap category"
    ),
    importance: RequirementImportance | None = Query(
        default=None, description="Filter recommendations by requirement importance"
    ),
    include_resolved: bool = Query(
        default=False,
        description="Include resolved recommendations (forward-compatible; Phase 5.2 synthesizes active recommendations only)",
    ),
    limit: int = Query(
        default=50, ge=1, le=100, description="Page limit for recommendation items"
    ),
    offset: int = Query(default=0, ge=0, description="Offset for recommendation items"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TargetRecommendationsReport:
    """Return deterministic, read-only recommendations for a candidate target."""
    service = RecommendationService(db)
    return service.get_target_recommendations(
        current_user,
        target_id,
        gap_category=gap_category,
        importance=importance,
        include_resolved=include_resolved,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/{target_id}/requirements/{requirement_id}",
    response_model=RoleRequirementResponse,
    status_code=status.HTTP_200_OK,
    summary="Get role requirement for target",
    description="Retrieves a specific role requirement by ID for a target.",
)
def get_target_requirement(
    target_id: uuid.UUID,
    requirement_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RoleRequirementResponse:
    """Get single role requirement by ID."""
    service = RoleRequirementService(db)
    return service.get_requirement(current_user, target_id, requirement_id)
