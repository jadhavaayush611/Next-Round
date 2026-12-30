import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.dependencies.auth import get_current_user
from app.models.role_requirement import RequirementImportance
from app.models.user import User
from app.schemas.preparation import PreparationRecommendationsResponse
from app.schemas.recommendation import GapCategory
from app.services.preparation_recommendation_service import (
    PreparationFilterNotFoundError,
    PreparationRecommendationError,
    PreparationRecommendationService,
    PreparationTargetNotFoundError,
    PreparationValidationError,
)

router = APIRouter()


def get_preparation_recommendation_service(
    db: Session = Depends(get_db),
) -> PreparationRecommendationService:
    """FastAPI dependency provider for PreparationRecommendationService."""
    return PreparationRecommendationService(db)


def _map_preparation_error(err: PreparationRecommendationError) -> HTTPException:
    if isinstance(
        err, (PreparationTargetNotFoundError, PreparationFilterNotFoundError)
    ):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(err))
    if isinstance(err, PreparationValidationError):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(err)
        )
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="An internal preparation recommendation error occurred.",
    )


@router.get(
    "/recommendations",
    response_model=PreparationRecommendationsResponse,
    status_code=status.HTTP_200_OK,
    summary="Get personalized preparation recommendations",
    description=(
        "Returns deterministic, candidate-scoped, read-only preparation recommendations "
        "combining Phase 5 formal target recommendations (enriched with curriculum "
        "resources and practice guidance) and target-independent general preparation "
        "suggestions from selected engineering disciplines."
    ),
)
def get_preparation_recommendations(
    target_id: uuid.UUID | None = Query(
        default=None,
        description="Optional explicit CandidateTarget ID; defaults to active target when present.",
    ),
    include_general: bool = Query(
        default=True,
        description="Include target-independent discipline/topic preparation suggestions.",
    ),
    discipline_id: uuid.UUID | None = Query(
        default=None,
        description="Optional active EngineeringDiscipline filter for general preparation.",
    ),
    subject_id: uuid.UUID | None = Query(
        default=None,
        description="Optional active Subject filter for general preparation.",
    ),
    topic_id: uuid.UUID | None = Query(
        default=None,
        description="Optional active Topic filter for general preparation.",
    ),
    gap_category: GapCategory | None = Query(
        default=None,
        description="Optional Phase 5 GapCategory filter for formal recommendations.",
    ),
    importance: RequirementImportance | None = Query(
        default=None,
        description="Optional RequirementImportance filter for formal recommendations.",
    ),
    items_per_group_limit: int = Query(
        default=3,
        ge=1,
        le=10,
        description="Maximum number of items per resource/practice group (1-10).",
    ),
    limit: int = Query(
        default=20,
        ge=1,
        le=50,
        description="Page limit for formal and general recommendation lists (1-50).",
    ),
    offset: int = Query(
        default=0,
        ge=0,
        description="Offset for formal and general recommendation lists (>= 0).",
    ),
    current_user: User = Depends(get_current_user),
    service: PreparationRecommendationService = Depends(
        get_preparation_recommendation_service
    ),
) -> PreparationRecommendationsResponse:
    """Return read-only personalized preparation recommendations for the authenticated candidate."""
    try:
        view = service.get_preparation_recommendations(
            current_user,
            target_id=target_id,
            include_general=include_general,
            discipline_id=discipline_id,
            subject_id=subject_id,
            topic_id=topic_id,
            gap_category=gap_category,
            importance=importance,
            items_per_group_limit=items_per_group_limit,
            limit=limit,
            offset=offset,
        )
    except PreparationRecommendationError as err:
        raise _map_preparation_error(err) from err
    return PreparationRecommendationsResponse.from_view(view)
