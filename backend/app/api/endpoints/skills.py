import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.dependencies.auth import require_admin
from app.models.user import User
from app.schemas.skill import SkillCreate, SkillResponse, SkillUpdate
from app.services.skill_service import (
    AliasCollisionError,
    AmbiguousSkillError,
    SkillAlreadyExistsError,
    SkillError,
    SkillNotFoundError,
    SkillService,
)

router = APIRouter()


def _map_skill_error(err: SkillError) -> HTTPException:
    if isinstance(err, SkillNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(err))
    if isinstance(
        err, (SkillAlreadyExistsError, AliasCollisionError, AmbiguousSkillError)
    ):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(err))
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="An internal skill service error occurred.",
    )


@router.post(
    "",
    response_model=SkillResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new canonical skill",
    description="Admin-only endpoint to register a new canonical skill in the catalog.",
)
def create_skill(
    payload: SkillCreate,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> SkillResponse:
    service = SkillService(db)
    try:
        return service.create_skill(payload)
    except SkillError as err:
        raise _map_skill_error(err) from err


@router.get(
    "",
    response_model=list[SkillResponse],
    status_code=status.HTTP_200_OK,
    summary="List canonical skills",
    description="Admin-only endpoint to list skills with category filter, search, pagination, and X-Total-Count.",
)
def list_skills(
    response: Response,
    category: str | None = Query(
        default=None, description="Filter by skill category (case-insensitive)"
    ),
    search: str | None = Query(
        default=None,
        description="Case-insensitive search across canonical_name and category",
    ),
    limit: int = Query(
        default=20,
        ge=1,
        le=100,
        description="Maximum number of skills to return",
    ),
    offset: int = Query(
        default=0,
        ge=0,
        description="Number of skills to skip for pagination",
    ),
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[SkillResponse]:
    service = SkillService(db)
    items, total = service.list_skills_paginated(
        category=category,
        search=search,
        limit=limit,
        offset=offset,
    )
    response.headers["X-Total-Count"] = str(total)
    return items


@router.get(
    "/categories",
    response_model=list[str],
    status_code=status.HTTP_200_OK,
    summary="List skill categories",
    description="Admin-only endpoint to list distinct skill categories.",
)
def list_skill_categories(
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[str]:
    service = SkillService(db)
    return service.list_categories()


@router.get(
    "/{skill_id}",
    response_model=SkillResponse,
    status_code=status.HTTP_200_OK,
    summary="Get skill by ID",
    description="Admin-only endpoint to retrieve a canonical skill by UUID.",
)
def get_skill(
    skill_id: uuid.UUID,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> SkillResponse:
    service = SkillService(db)
    try:
        return service.get_skill(skill_id)
    except SkillError as err:
        raise _map_skill_error(err) from err


@router.patch(
    "/{skill_id}",
    response_model=SkillResponse,
    status_code=status.HTTP_200_OK,
    summary="Update skill",
    description="Admin-only endpoint to update a canonical skill's name, category, or aliases.",
)
def update_skill(
    skill_id: uuid.UUID,
    payload: SkillUpdate,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> SkillResponse:
    service = SkillService(db)
    try:
        return service.update_skill(skill_id, payload)
    except SkillError as err:
        raise _map_skill_error(err) from err
