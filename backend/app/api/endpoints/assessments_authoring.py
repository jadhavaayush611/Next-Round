import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.dependencies.auth import require_admin
from app.models.assessment_definition import (
    AssessmentDifficulty,
    AssessmentStatus,
    AssessmentType,
)
from app.models.user import User
from app.schemas.assessment import (
    AssessmentAuthorDetailResponse,
    AssessmentAuthorItemResponse,
    AssessmentDefinitionCreate,
    AssessmentDefinitionUpdate,
    AssessmentTaskAuthorResponse,
    AssessmentTaskCreate,
    AssessmentTaskReorderRequest,
    AssessmentTaskUpdate,
    EvaluationRubricCreate,
    EvaluationRubricResponse,
)
from app.services.assessment_catalog_service import (
    AssessmentCatalogError,
    AssessmentCatalogService,
    AssessmentConflictError,
    AssessmentImmutableError,
    AssessmentNotFoundError,
    AssessmentValidationError,
    RubricNotFoundError,
    TaskNotFoundError,
)

router = APIRouter()


def _map_authoring_error(err: AssessmentCatalogError) -> HTTPException:
    if isinstance(
        err, (AssessmentNotFoundError, TaskNotFoundError, RubricNotFoundError)
    ):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(err))
    if isinstance(err, (AssessmentImmutableError, AssessmentConflictError)):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(err))
    if isinstance(err, AssessmentValidationError):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(err)
        )
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="An internal assessment authoring error occurred.",
    )


# ==============================================================================
# Assessment Definitions & Version Lifecycle (Admin-Only)
# ==============================================================================


@router.post(
    "",
    response_model=AssessmentAuthorDetailResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new DRAFT assessment definition",
)
def create_assessment_definition(
    payload: AssessmentDefinitionCreate,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> AssessmentAuthorDetailResponse:
    service = AssessmentCatalogService(db)
    try:
        created = service.create_definition(payload)
        return service.get_definition_for_authoring(created.id)
    except AssessmentCatalogError as err:
        raise _map_authoring_error(err) from err


@router.get(
    "",
    response_model=list[AssessmentAuthorItemResponse],
    status_code=status.HTTP_200_OK,
    summary="List all assessment definition versions",
)
def list_assessment_definitions(
    response: Response,
    identifier: str | None = Query(
        default=None, description="Filter by exact assessment identifier"
    ),
    status_filter: AssessmentStatus | None = Query(
        default=None, alias="status", description="Filter by lifecycle status"
    ),
    assessment_type: AssessmentType | None = Query(
        default=None, description="Filter by assessment type"
    ),
    difficulty: AssessmentDifficulty | None = Query(
        default=None, description="Filter by difficulty level"
    ),
    skill_id: uuid.UUID | None = Query(
        default=None, description="Filter by linked canonical skill ID"
    ),
    search: str | None = Query(
        default=None,
        description="Case-insensitive search across identifier, title, and description",
    ),
    limit: int = Query(
        default=20,
        ge=1,
        le=100,
        description="Maximum number of assessment versions to return",
    ),
    offset: int = Query(
        default=0,
        ge=0,
        description="Number of assessment versions to skip for pagination",
    ),
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[AssessmentAuthorItemResponse]:
    service = AssessmentCatalogService(db)
    items, total = service.list_definitions_for_authoring(
        identifier=identifier,
        status=status_filter,
        assessment_type=assessment_type,
        difficulty=difficulty,
        skill_id=skill_id,
        search=search,
        limit=limit,
        offset=offset,
    )
    response.headers["X-Total-Count"] = str(total)
    return items


@router.get(
    "/{definition_id}",
    response_model=AssessmentAuthorDetailResponse,
    status_code=status.HTTP_200_OK,
    summary="Get authoring detail for an assessment definition",
)
def get_assessment_definition(
    definition_id: uuid.UUID,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> AssessmentAuthorDetailResponse:
    service = AssessmentCatalogService(db)
    try:
        return service.get_definition_for_authoring(definition_id)
    except AssessmentCatalogError as err:
        raise _map_authoring_error(err) from err


@router.patch(
    "/{definition_id}",
    response_model=AssessmentAuthorDetailResponse,
    status_code=status.HTTP_200_OK,
    summary="Update DRAFT assessment definition metadata",
)
def update_draft_assessment_definition(
    definition_id: uuid.UUID,
    payload: AssessmentDefinitionUpdate,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> AssessmentAuthorDetailResponse:
    service = AssessmentCatalogService(db)
    try:
        updated = service.update_draft_definition(definition_id, payload)
        return service.get_definition_for_authoring(updated.id)
    except AssessmentCatalogError as err:
        raise _map_authoring_error(err) from err


@router.post(
    "/{definition_id}/revisions",
    response_model=AssessmentAuthorDetailResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Clone an assessment definition into a new DRAFT revision",
)
def create_assessment_revision(
    definition_id: uuid.UUID,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> AssessmentAuthorDetailResponse:
    service = AssessmentCatalogService(db)
    try:
        revision = service.create_revision(definition_id)
        return service.get_definition_for_authoring(revision.id)
    except AssessmentCatalogError as err:
        raise _map_authoring_error(err) from err


@router.post(
    "/{definition_id}/publish",
    response_model=AssessmentAuthorDetailResponse,
    status_code=status.HTTP_200_OK,
    summary="Publish a DRAFT assessment definition",
)
def publish_assessment_definition(
    definition_id: uuid.UUID,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> AssessmentAuthorDetailResponse:
    service = AssessmentCatalogService(db)
    try:
        published = service.publish_assessment(definition_id)
        return service.get_definition_for_authoring(published.id)
    except AssessmentCatalogError as err:
        raise _map_authoring_error(err) from err


@router.post(
    "/{definition_id}/deprecate",
    response_model=AssessmentAuthorDetailResponse,
    status_code=status.HTTP_200_OK,
    summary="Deprecate a PUBLISHED assessment definition",
)
def deprecate_assessment_definition(
    definition_id: uuid.UUID,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> AssessmentAuthorDetailResponse:
    service = AssessmentCatalogService(db)
    try:
        deprecated = service.deprecate_assessment(definition_id)
        return service.get_definition_for_authoring(deprecated.id)
    except AssessmentCatalogError as err:
        raise _map_authoring_error(err) from err


# ==============================================================================
# Tasks (Admin-Only)
# ==============================================================================


@router.post(
    "/{definition_id}/tasks",
    response_model=AssessmentTaskAuthorResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Add a task to a DRAFT assessment definition",
)
def add_task_to_draft_definition(
    definition_id: uuid.UUID,
    payload: AssessmentTaskCreate,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> AssessmentTaskAuthorResponse:
    service = AssessmentCatalogService(db)
    try:
        task = service.add_task_to_draft(definition_id, payload)
        return service.to_author_task_response(task)
    except AssessmentCatalogError as err:
        raise _map_authoring_error(err) from err


@router.put(
    "/{definition_id}/tasks/order",
    response_model=list[AssessmentTaskAuthorResponse],
    status_code=status.HTTP_200_OK,
    summary="Atomically reorder all tasks in a DRAFT assessment definition",
)
def reorder_draft_definition_tasks(
    definition_id: uuid.UUID,
    payload: AssessmentTaskReorderRequest,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[AssessmentTaskAuthorResponse]:
    service = AssessmentCatalogService(db)
    try:
        tasks = service.reorder_draft_tasks(definition_id, payload.task_ids)
        return [service.to_author_task_response(t) for t in tasks]
    except AssessmentCatalogError as err:
        raise _map_authoring_error(err) from err


@router.patch(
    "/tasks/{task_id}",
    response_model=AssessmentTaskAuthorResponse,
    status_code=status.HTTP_200_OK,
    summary="Update a task in a DRAFT assessment definition",
)
def update_draft_task(
    task_id: uuid.UUID,
    payload: AssessmentTaskUpdate,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> AssessmentTaskAuthorResponse:
    service = AssessmentCatalogService(db)
    try:
        task = service.update_draft_task(task_id, payload)
        return service.to_author_task_response(task)
    except AssessmentCatalogError as err:
        raise _map_authoring_error(err) from err


@router.delete(
    "/tasks/{task_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a task from a DRAFT assessment definition",
)
def delete_draft_task(
    task_id: uuid.UUID,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> Response:
    service = AssessmentCatalogService(db)
    try:
        service.delete_draft_task(task_id)
    except AssessmentCatalogError as err:
        raise _map_authoring_error(err) from err
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ==============================================================================
# Rubrics (Admin-Only)
# ==============================================================================


@router.put(
    "/tasks/{task_id}/rubric",
    response_model=EvaluationRubricResponse,
    status_code=status.HTTP_200_OK,
    summary="Create or replace the evaluation rubric for a DRAFT task",
)
def set_draft_task_rubric(
    task_id: uuid.UUID,
    payload: EvaluationRubricCreate,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> EvaluationRubricResponse:
    service = AssessmentCatalogService(db)
    try:
        rubric = service.set_task_rubric(task_id, payload)
        return EvaluationRubricResponse.model_validate(rubric)
    except AssessmentCatalogError as err:
        raise _map_authoring_error(err) from err
