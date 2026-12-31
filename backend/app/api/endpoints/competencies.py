import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.dependencies.auth import require_admin
from app.models.competency import CompetencyDimension
from app.models.user import User
from app.schemas.competency import (
    CompetencyCreate,
    CompetencyResponse,
    CompetencyUpdate,
)
from app.services.competency_service import (
    CompetencyAlreadyExistsError,
    CompetencyNotFoundError,
    CompetencyService,
    CompetencyServiceError,
    CompetencyValidationError,
    SkillNameCollisionError,
    SkillNotFoundError,
)

router = APIRouter()


def _map_competency_error(err: CompetencyServiceError) -> HTTPException:
    if isinstance(err, CompetencyNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(err))
    if isinstance(err, (CompetencyAlreadyExistsError, CompetencyValidationError)):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(err))
    if isinstance(err, (SkillNotFoundError, SkillNameCollisionError)):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(err)
        )
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="An internal competency service error occurred.",
    )


@router.post(
    "",
    response_model=CompetencyResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new competency",
    description="Admin-only endpoint to register a new technical competency grounded in a canonical Skill.",
)
def create_competency(
    payload: CompetencyCreate,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> CompetencyResponse:
    service = CompetencyService(db)
    try:
        return service.create_competency(payload)
    except CompetencyServiceError as err:
        raise _map_competency_error(err) from err


@router.get(
    "",
    response_model=list[CompetencyResponse],
    status_code=status.HTTP_200_OK,
    summary="List competencies",
    description="Admin-only endpoint to list competencies with filtering, search, pagination, and X-Total-Count.",
)
def list_competencies(
    response: Response,
    skill_id: uuid.UUID | None = Query(
        default=None, description="Filter by canonical skill ID"
    ),
    dimension: CompetencyDimension | None = Query(
        default=None, description="Filter by competency dimension"
    ),
    is_active: bool | None = Query(default=None, description="Filter by active status"),
    search: str | None = Query(
        default=None,
        description="Case-insensitive search across identifier, name, and description",
    ),
    limit: int = Query(
        default=20,
        ge=1,
        le=100,
        description="Maximum number of competencies to return",
    ),
    offset: int = Query(
        default=0,
        ge=0,
        description="Number of competencies to skip for pagination",
    ),
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[CompetencyResponse]:
    service = CompetencyService(db)
    items, total = service.list_competencies_paginated(
        skill_id=skill_id,
        dimension=dimension,
        is_active=is_active,
        search=search,
        limit=limit,
        offset=offset,
    )
    response.headers["X-Total-Count"] = str(total)
    return items


@router.get(
    "/{competency_id}",
    response_model=CompetencyResponse,
    status_code=status.HTTP_200_OK,
    summary="Get competency by ID",
    description="Admin-only endpoint to retrieve a competency by UUID.",
)
def get_competency(
    competency_id: uuid.UUID,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> CompetencyResponse:
    service = CompetencyService(db)
    try:
        return service.get_competency(competency_id)
    except CompetencyServiceError as err:
        raise _map_competency_error(err) from err


@router.patch(
    "/{competency_id}",
    response_model=CompetencyResponse,
    status_code=status.HTTP_200_OK,
    summary="Update competency",
    description="Admin-only endpoint to update competency metadata or active lifecycle state.",
)
def update_competency(
    competency_id: uuid.UUID,
    payload: CompetencyUpdate,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> CompetencyResponse:
    service = CompetencyService(db)
    try:
        return service.update_competency(competency_id, payload)
    except CompetencyServiceError as err:
        raise _map_competency_error(err) from err
