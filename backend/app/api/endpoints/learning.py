import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.dependencies.auth import get_current_user
from app.models.learning_content import (
    ExternalAccessType,
    ExternalResourceType,
    LearningDifficulty,
    ResourceAvailabilityStatus,
    StudyMaterialType,
)
from app.models.user import User
from app.schemas.learning_content import (
    ExternalResourceResponse,
    StudyMaterialDetailResponse,
    StudyMaterialSummaryResponse,
    TopicLearningCatalogResponse,
)
from app.services.learning_content_service import (
    ContentNotFoundError,
    ContentValidationError,
    LearningContentService,
)

router = APIRouter()


@router.get(
    "/materials",
    response_model=list[StudyMaterialSummaryResponse],
    status_code=status.HTTP_200_OK,
    summary="List published study materials",
)
def list_materials(
    response: Response,
    discipline_id: uuid.UUID | None = Query(default=None),
    subject_id: uuid.UUID | None = Query(default=None),
    topic_id: uuid.UUID | None = Query(default=None),
    learning_objective_id: uuid.UUID | None = Query(default=None),
    skill_id: uuid.UUID | None = Query(default=None),
    material_type: StudyMaterialType | None = Query(default=None),
    difficulty: LearningDifficulty | None = Query(default=None),
    search: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[StudyMaterialSummaryResponse]:
    service = LearningContentService(db)
    try:
        items, total = service.list_published_materials(
            discipline_id=discipline_id,
            subject_id=subject_id,
            topic_id=topic_id,
            learning_objective_id=learning_objective_id,
            skill_id=skill_id,
            material_type=material_type,
            difficulty=difficulty,
            search=search,
            limit=limit,
            offset=offset,
        )
    except ContentNotFoundError as err:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(err),
        ) from err
    except ContentValidationError as err:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(err),
        ) from err
    response.headers["X-Total-Count"] = str(total)
    return items


@router.get(
    "/materials/{id_or_identifier}",
    response_model=StudyMaterialDetailResponse,
    status_code=status.HTTP_200_OK,
    summary="Get published study material detail",
)
def get_material(
    id_or_identifier: str,
    version: int | None = Query(default=None, ge=1),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> StudyMaterialDetailResponse:
    service = LearningContentService(db)
    try:
        return service.get_published_material(id_or_identifier, version=version)
    except ContentNotFoundError as err:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(err),
        ) from err
    except ContentValidationError as err:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(err),
        ) from err


@router.get(
    "/external-resources",
    response_model=list[ExternalResourceResponse],
    status_code=status.HTTP_200_OK,
    summary="List published external learning resources",
)
def list_external_resources(
    response: Response,
    discipline_id: uuid.UUID | None = Query(default=None),
    subject_id: uuid.UUID | None = Query(default=None),
    topic_id: uuid.UUID | None = Query(default=None),
    learning_objective_id: uuid.UUID | None = Query(default=None),
    skill_id: uuid.UUID | None = Query(default=None),
    resource_type: ExternalResourceType | None = Query(default=None),
    access_type: ExternalAccessType | None = Query(default=None),
    difficulty: LearningDifficulty | None = Query(default=None),
    availability_status: ResourceAvailabilityStatus | None = Query(default=None),
    search: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[ExternalResourceResponse]:
    service = LearningContentService(db)
    try:
        items, total = service.list_published_external_resources(
            discipline_id=discipline_id,
            subject_id=subject_id,
            topic_id=topic_id,
            learning_objective_id=learning_objective_id,
            skill_id=skill_id,
            resource_type=resource_type,
            access_type=access_type,
            difficulty=difficulty,
            availability_status=availability_status,
            search=search,
            limit=limit,
            offset=offset,
        )
    except ContentNotFoundError as err:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(err),
        ) from err
    except ContentValidationError as err:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(err),
        ) from err
    response.headers["X-Total-Count"] = str(total)
    return items


@router.get(
    "/topics/{topic_id}/catalog",
    response_model=TopicLearningCatalogResponse,
    status_code=status.HTTP_200_OK,
    summary="Get combined published learning catalog for a topic",
)
def get_topic_catalog(
    topic_id: uuid.UUID,
    materials_limit: int = Query(default=20, ge=1, le=100),
    materials_offset: int = Query(default=0, ge=0),
    resources_limit: int = Query(default=20, ge=1, le=100),
    resources_offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TopicLearningCatalogResponse:
    service = LearningContentService(db)
    try:
        return service.get_topic_catalog(
            topic_id,
            materials_limit=materials_limit,
            materials_offset=materials_offset,
            resources_limit=resources_limit,
            resources_offset=resources_offset,
        )
    except ContentNotFoundError as err:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(err),
        ) from err
    except ContentValidationError as err:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(err),
        ) from err
