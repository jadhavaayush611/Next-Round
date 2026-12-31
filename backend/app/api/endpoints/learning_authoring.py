import uuid

from fastapi import APIRouter, Body, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.dependencies.auth import require_admin
from app.models.user import User
from app.schemas.learning_content import (
    ExternalResourceArchiveRequest,
    ExternalResourceAuthorResponse,
    ExternalResourceAvailabilityUpdate,
    ExternalResourceCreate,
    ExternalResourceUpdate,
    StudyMaterialAuthorResponse,
    StudyMaterialCreate,
    StudyMaterialRevisionCreate,
    StudyMaterialUpdate,
)
from app.services.learning_content_service import (
    ContentConflictError,
    ContentNotFoundError,
    ContentValidationError,
    LearningContentService,
)

router = APIRouter()


def _handle_service_error(err: Exception) -> HTTPException:
    if isinstance(err, ContentNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(err))
    if isinstance(err, ContentConflictError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(err))
    if isinstance(err, ContentValidationError):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(err)
        )
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(err)
    )


# ==============================================================================
# StudyMaterial Authoring (Admin-Only)
# ==============================================================================


@router.post(
    "/materials",
    response_model=StudyMaterialAuthorResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create draft study material (v1)",
)
def create_draft_material(
    payload: StudyMaterialCreate,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> StudyMaterialAuthorResponse:
    service = LearningContentService(db)
    try:
        return service.create_draft_material(payload, author=current_admin)
    except (ContentNotFoundError, ContentConflictError, ContentValidationError) as err:
        raise _handle_service_error(err) from err


@router.patch(
    "/materials/{material_id}",
    response_model=StudyMaterialAuthorResponse,
    status_code=status.HTTP_200_OK,
    summary="Update draft study material",
)
def update_draft_material(
    material_id: uuid.UUID,
    payload: StudyMaterialUpdate,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> StudyMaterialAuthorResponse:
    service = LearningContentService(db)
    try:
        return service.update_draft_material(material_id, payload)
    except (ContentNotFoundError, ContentConflictError, ContentValidationError) as err:
        raise _handle_service_error(err) from err


@router.post(
    "/materials/{identifier}/revisions",
    response_model=StudyMaterialAuthorResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create new draft revision of a study material",
)
def create_material_revision(
    identifier: str,
    payload: StudyMaterialRevisionCreate = Body(
        default_factory=StudyMaterialRevisionCreate
    ),
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> StudyMaterialAuthorResponse:
    service = LearningContentService(db)
    try:
        return service.create_material_revision(
            identifier, payload, author=current_admin
        )
    except (ContentNotFoundError, ContentConflictError, ContentValidationError) as err:
        raise _handle_service_error(err) from err


@router.post(
    "/materials/{material_id}/publish",
    response_model=StudyMaterialAuthorResponse,
    status_code=status.HTTP_200_OK,
    summary="Publish draft study material",
)
def publish_material(
    material_id: uuid.UUID,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> StudyMaterialAuthorResponse:
    service = LearningContentService(db)
    try:
        return service.publish_material(material_id)
    except (ContentNotFoundError, ContentConflictError, ContentValidationError) as err:
        raise _handle_service_error(err) from err


@router.post(
    "/materials/{material_id}/archive",
    response_model=StudyMaterialAuthorResponse,
    status_code=status.HTTP_200_OK,
    summary="Archive study material",
)
def archive_material(
    material_id: uuid.UUID,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> StudyMaterialAuthorResponse:
    service = LearningContentService(db)
    try:
        return service.archive_material(material_id)
    except (ContentNotFoundError, ContentConflictError, ContentValidationError) as err:
        raise _handle_service_error(err) from err


# ==============================================================================
# ExternalResource Authoring (Admin-Only)
# ==============================================================================


@router.post(
    "/external-resources",
    response_model=ExternalResourceAuthorResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create draft external resource",
)
def create_external_resource(
    payload: ExternalResourceCreate,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> ExternalResourceAuthorResponse:
    service = LearningContentService(db)
    try:
        return service.create_external_resource(payload, author=current_admin)
    except (ContentNotFoundError, ContentConflictError, ContentValidationError) as err:
        raise _handle_service_error(err) from err


@router.patch(
    "/external-resources/{resource_id}",
    response_model=ExternalResourceAuthorResponse,
    status_code=status.HTTP_200_OK,
    summary="Update external resource metadata and topic links",
)
def update_external_resource(
    resource_id: uuid.UUID,
    payload: ExternalResourceUpdate,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> ExternalResourceAuthorResponse:
    service = LearningContentService(db)
    try:
        return service.update_external_resource(resource_id, payload)
    except (ContentNotFoundError, ContentConflictError, ContentValidationError) as err:
        raise _handle_service_error(err) from err


@router.patch(
    "/external-resources/{resource_id}/availability",
    response_model=ExternalResourceAuthorResponse,
    status_code=status.HTTP_200_OK,
    summary="Update external resource availability metadata",
)
def update_external_resource_availability(
    resource_id: uuid.UUID,
    payload: ExternalResourceAvailabilityUpdate,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> ExternalResourceAuthorResponse:
    service = LearningContentService(db)
    try:
        return service.update_external_resource_availability(resource_id, payload)
    except (ContentNotFoundError, ContentConflictError, ContentValidationError) as err:
        raise _handle_service_error(err) from err


@router.post(
    "/external-resources/{resource_id}/publish",
    response_model=ExternalResourceAuthorResponse,
    status_code=status.HTTP_200_OK,
    summary="Publish draft external resource",
)
def publish_external_resource(
    resource_id: uuid.UUID,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> ExternalResourceAuthorResponse:
    service = LearningContentService(db)
    try:
        return service.publish_external_resource(resource_id)
    except (ContentNotFoundError, ContentConflictError, ContentValidationError) as err:
        raise _handle_service_error(err) from err


@router.post(
    "/external-resources/{resource_id}/archive",
    response_model=ExternalResourceAuthorResponse,
    status_code=status.HTTP_200_OK,
    summary="Archive external resource",
)
def archive_external_resource(
    resource_id: uuid.UUID,
    payload: ExternalResourceArchiveRequest | None = Body(default=None),
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> ExternalResourceAuthorResponse:
    service = LearningContentService(db)
    try:
        return service.archive_external_resource(resource_id, payload)
    except (ContentNotFoundError, ContentConflictError, ContentValidationError) as err:
        raise _handle_service_error(err) from err
