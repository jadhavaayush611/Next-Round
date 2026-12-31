import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.dependencies.auth import get_current_user
from app.models.study_plan import StudyPlanStatus
from app.models.user import User
from app.schemas.study_plan import (
    PlannedActivityCompletionRequest,
    PlannedActivityCreateRequest,
    PlannedActivityResponse,
    PlannedActivityUpdateRequest,
    StudyPlanCreateRequest,
    StudyPlanFromPreparationRequest,
    StudyPlanImportPreparationRequest,
    StudyPlanImportPreparationResponse,
    StudyPlanListResponse,
    StudyPlanProgressResponse,
    StudyPlanResponse,
    StudyPlanSummaryResponse,
    StudyPlanTopicCreateRequest,
    StudyPlanTopicReorderRequest,
    StudyPlanTopicResponse,
    StudyPlanTopicUpdateRequest,
    StudyPlanUpdateRequest,
)
from app.services.study_plan_preparation_service import StudyPlanPreparationService
from app.services.study_plan_progress_service import StudyPlanProgressService
from app.services.study_plan_service import (
    PlannedActivityNotFoundError,
    PlannedActivityReferenceNotFoundError,
    StudyPlanConflictError,
    StudyPlanError,
    StudyPlanNotFoundError,
    StudyPlanProfileNotFoundError,
    StudyPlanService,
    StudyPlanStateError,
    StudyPlanTopicCatalogNotFoundError,
    StudyPlanTopicNotFoundError,
    StudyPlanValidationError,
)

router = APIRouter()


def get_study_plan_service(
    db: Session = Depends(get_db),
) -> StudyPlanService:
    """FastAPI dependency provider for StudyPlanService."""
    return StudyPlanService(db)


def get_study_plan_progress_service(
    db: Session = Depends(get_db),
) -> StudyPlanProgressService:
    """FastAPI dependency provider for StudyPlanProgressService."""
    return StudyPlanProgressService(db)


def get_study_plan_preparation_service(
    db: Session = Depends(get_db),
) -> StudyPlanPreparationService:
    """FastAPI dependency provider for StudyPlanPreparationService."""
    return StudyPlanPreparationService(db)


def _map_study_plan_error(err: StudyPlanError) -> HTTPException:
    if isinstance(
        err,
        (
            StudyPlanProfileNotFoundError,
            StudyPlanNotFoundError,
            StudyPlanTopicNotFoundError,
            PlannedActivityNotFoundError,
            StudyPlanTopicCatalogNotFoundError,
            PlannedActivityReferenceNotFoundError,
        ),
    ):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(err))
    if isinstance(err, (StudyPlanStateError, StudyPlanConflictError)):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(err))
    if isinstance(err, StudyPlanValidationError):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(err)
        )
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="An internal study plan error occurred.",
    )


def _require_non_null_patch_field(
    fields_set: set[str], field_name: str, value: Any
) -> None:
    if field_name in fields_set and value is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"{field_name} cannot be null.",
        )


# ==============================================================================
# Study Plan Lifecycle & Metadata
# ==============================================================================


@router.post(
    "",
    response_model=StudyPlanResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a candidate study plan",
)
def create_study_plan(
    request: StudyPlanCreateRequest,
    current_user: User = Depends(get_current_user),
    service: StudyPlanService = Depends(get_study_plan_service),
) -> StudyPlanResponse:
    try:
        view = service.create_plan(
            current_user.id,
            title=request.title,
            description=request.description,
            start_date=request.start_date,
            target_date=request.target_date,
            weekly_study_minutes=request.weekly_study_minutes,
        )
    except StudyPlanError as err:
        raise _map_study_plan_error(err) from err
    return StudyPlanResponse.from_view(view)


@router.get(
    "",
    response_model=StudyPlanListResponse,
    status_code=status.HTTP_200_OK,
    summary="List candidate study plans",
)
def list_study_plans(
    response: Response,
    plan_status: StudyPlanStatus | None = Query(default=None, alias="status"),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    service: StudyPlanService = Depends(get_study_plan_service),
) -> StudyPlanListResponse:
    try:
        plans, total = service.list_plans(
            current_user.id,
            status=plan_status,
            limit=limit,
            offset=offset,
        )
    except StudyPlanError as err:
        raise _map_study_plan_error(err) from err
    response.headers["X-Total-Count"] = str(total)
    return StudyPlanListResponse(
        items=[StudyPlanSummaryResponse.from_view(p) for p in plans],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/from-preparation",
    response_model=StudyPlanResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a study plan from preparation recommendations",
)
def create_study_plan_from_preparation(
    request: StudyPlanFromPreparationRequest,
    current_user: User = Depends(get_current_user),
    service: StudyPlanPreparationService = Depends(get_study_plan_preparation_service),
) -> StudyPlanResponse:
    """
    Create an editable StudyPlan from read-only preparation recommendations.
    This is a one-time materialization; StudyPlan does not retain a target FK.
    """
    try:
        view = service.create_from_preparation(
            current_user,
            title=request.title,
            description=request.description,
            start_date=request.start_date,
            target_date=request.target_date,
            weekly_study_minutes=request.weekly_study_minutes,
            mode=request.mode,
            target_id=request.target_id,
            discipline_id=request.discipline_id,
            subject_id=request.subject_id,
            topic_id=request.topic_id,
            gap_category=request.gap_category,
            importance=request.importance,
            selected_topic_ids=request.selected_topic_ids,
            include_study_materials=request.include_study_materials,
            include_external_resources=request.include_external_resources,
            include_practice_items=request.include_practice_items,
            items_per_group_limit=request.items_per_group_limit,
            default_week_number=request.default_week_number,
        )
    except StudyPlanError as err:
        raise _map_study_plan_error(err) from err
    return StudyPlanResponse.from_view(view)


@router.post(
    "/{plan_id}/import-preparation",
    response_model=StudyPlanImportPreparationResponse,
    status_code=status.HTTP_200_OK,
    summary="Idempotently import preparation recommendations into an existing study plan",
)
def import_preparation_into_study_plan(
    plan_id: uuid.UUID,
    request: StudyPlanImportPreparationRequest,
    current_user: User = Depends(get_current_user),
    service: StudyPlanPreparationService = Depends(get_study_plan_preparation_service),
) -> StudyPlanImportPreparationResponse:
    """
    Idempotently merge preparation recommendations into an ACTIVE or PAUSED StudyPlan
    without altering existing topics, activity statuses, or completion timestamps.
    """
    try:
        result = service.import_from_preparation(
            current_user,
            plan_id,
            mode=request.mode,
            target_id=request.target_id,
            discipline_id=request.discipline_id,
            subject_id=request.subject_id,
            topic_id=request.topic_id,
            gap_category=request.gap_category,
            importance=request.importance,
            selected_topic_ids=request.selected_topic_ids,
            include_study_materials=request.include_study_materials,
            include_external_resources=request.include_external_resources,
            include_practice_items=request.include_practice_items,
            items_per_group_limit=request.items_per_group_limit,
            default_week_number=request.default_week_number,
        )
    except StudyPlanError as err:
        raise _map_study_plan_error(err) from err
    return StudyPlanImportPreparationResponse(
        added_topics_count=result.added_topics_count,
        reused_topics_count=result.reused_topics_count,
        added_activities_count=result.added_activities_count,
        skipped_duplicate_activities_count=result.skipped_duplicate_activities_count,
        plan=StudyPlanResponse.from_view(result.plan),
    )


@router.get(
    "/{plan_id}",
    response_model=StudyPlanResponse,
    status_code=status.HTTP_200_OK,
    summary="Get a candidate study plan",
)
def get_study_plan(
    plan_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    service: StudyPlanService = Depends(get_study_plan_service),
) -> StudyPlanResponse:
    try:
        view = service.get_plan(current_user.id, plan_id)
    except StudyPlanError as err:
        raise _map_study_plan_error(err) from err
    return StudyPlanResponse.from_view(view)


@router.get(
    "/{plan_id}/progress",
    response_model=StudyPlanProgressResponse,
    status_code=status.HTTP_200_OK,
    summary="Get read-only study plan progress and actual practice activity",
)
def get_study_plan_progress(
    plan_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    service: StudyPlanProgressService = Depends(get_study_plan_progress_service),
) -> StudyPlanProgressResponse:
    try:
        view = service.get_plan_progress(current_user.id, plan_id)
    except StudyPlanError as err:
        raise _map_study_plan_error(err) from err
    return StudyPlanProgressResponse.from_view(view)


@router.patch(
    "/{plan_id}",
    response_model=StudyPlanResponse,
    status_code=status.HTTP_200_OK,
    summary="Update candidate study plan metadata",
)
def update_study_plan(
    plan_id: uuid.UUID,
    request: StudyPlanUpdateRequest,
    current_user: User = Depends(get_current_user),
    service: StudyPlanService = Depends(get_study_plan_service),
) -> StudyPlanResponse:
    fields = request.model_fields_set
    _require_non_null_patch_field(fields, "title", request.title)
    _require_non_null_patch_field(fields, "start_date", request.start_date)

    kwargs: dict[str, Any] = {}
    if "title" in fields:
        kwargs["title"] = request.title
    if "description" in fields:
        kwargs["description"] = request.description
    if "start_date" in fields:
        kwargs["start_date"] = request.start_date
    if "target_date" in fields:
        kwargs["target_date"] = request.target_date
    if "weekly_study_minutes" in fields:
        kwargs["weekly_study_minutes"] = request.weekly_study_minutes

    try:
        view = service.update_plan(current_user.id, plan_id, **kwargs)
    except StudyPlanError as err:
        raise _map_study_plan_error(err) from err
    return StudyPlanResponse.from_view(view)


@router.post(
    "/{plan_id}/pause",
    response_model=StudyPlanResponse,
    status_code=status.HTTP_200_OK,
    summary="Pause an active study plan",
)
def pause_study_plan(
    plan_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    service: StudyPlanService = Depends(get_study_plan_service),
) -> StudyPlanResponse:
    try:
        view = service.pause_plan(current_user.id, plan_id)
    except StudyPlanError as err:
        raise _map_study_plan_error(err) from err
    return StudyPlanResponse.from_view(view)


@router.post(
    "/{plan_id}/resume",
    response_model=StudyPlanResponse,
    status_code=status.HTTP_200_OK,
    summary="Resume a paused study plan",
)
def resume_study_plan(
    plan_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    service: StudyPlanService = Depends(get_study_plan_service),
) -> StudyPlanResponse:
    try:
        view = service.resume_plan(current_user.id, plan_id)
    except StudyPlanError as err:
        raise _map_study_plan_error(err) from err
    return StudyPlanResponse.from_view(view)


@router.post(
    "/{plan_id}/complete",
    response_model=StudyPlanResponse,
    status_code=status.HTTP_200_OK,
    summary="Mark a study plan as completed",
)
def complete_study_plan(
    plan_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    service: StudyPlanService = Depends(get_study_plan_service),
) -> StudyPlanResponse:
    try:
        view = service.complete_plan(current_user.id, plan_id)
    except StudyPlanError as err:
        raise _map_study_plan_error(err) from err
    return StudyPlanResponse.from_view(view)


@router.post(
    "/{plan_id}/reopen",
    response_model=StudyPlanResponse,
    status_code=status.HTTP_200_OK,
    summary="Reopen a completed study plan",
)
def reopen_study_plan(
    plan_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    service: StudyPlanService = Depends(get_study_plan_service),
) -> StudyPlanResponse:
    try:
        view = service.reopen_plan(current_user.id, plan_id)
    except StudyPlanError as err:
        raise _map_study_plan_error(err) from err
    return StudyPlanResponse.from_view(view)


@router.post(
    "/{plan_id}/archive",
    response_model=StudyPlanResponse,
    status_code=status.HTTP_200_OK,
    summary="Archive a study plan",
)
def archive_study_plan(
    plan_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    service: StudyPlanService = Depends(get_study_plan_service),
) -> StudyPlanResponse:
    try:
        view = service.archive_plan(current_user.id, plan_id)
    except StudyPlanError as err:
        raise _map_study_plan_error(err) from err
    return StudyPlanResponse.from_view(view)


# ==============================================================================
# Study Plan Topics
# ==============================================================================


@router.post(
    "/{plan_id}/topics",
    response_model=StudyPlanTopicResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Add a topic to a study plan",
)
def add_study_plan_topic(
    plan_id: uuid.UUID,
    request: StudyPlanTopicCreateRequest,
    current_user: User = Depends(get_current_user),
    service: StudyPlanService = Depends(get_study_plan_service),
) -> StudyPlanTopicResponse:
    try:
        view = service.add_topic(
            current_user.id,
            plan_id,
            topic_id=request.topic_id,
            order_index=request.order_index,
        )
    except StudyPlanError as err:
        raise _map_study_plan_error(err) from err
    return StudyPlanTopicResponse.from_view(view)


@router.put(
    "/{plan_id}/topics/reorder",
    response_model=StudyPlanResponse,
    status_code=status.HTTP_200_OK,
    summary="Reorder all topics in a study plan",
)
def reorder_study_plan_topics(
    plan_id: uuid.UUID,
    request: StudyPlanTopicReorderRequest,
    current_user: User = Depends(get_current_user),
    service: StudyPlanService = Depends(get_study_plan_service),
) -> StudyPlanResponse:
    try:
        view = service.reorder_topics(
            current_user.id,
            plan_id,
            request.ordered_plan_topic_ids,
        )
    except StudyPlanError as err:
        raise _map_study_plan_error(err) from err
    return StudyPlanResponse.from_view(view)


@router.patch(
    "/{plan_id}/topics/{plan_topic_id}",
    response_model=StudyPlanTopicResponse,
    status_code=status.HTTP_200_OK,
    summary="Update a study plan topic",
)
def update_study_plan_topic(
    plan_id: uuid.UUID,
    plan_topic_id: uuid.UUID,
    request: StudyPlanTopicUpdateRequest,
    current_user: User = Depends(get_current_user),
    service: StudyPlanService = Depends(get_study_plan_service),
) -> StudyPlanTopicResponse:
    fields = request.model_fields_set
    _require_non_null_patch_field(fields, "status", request.status)
    _require_non_null_patch_field(fields, "order_index", request.order_index)

    kwargs: dict[str, Any] = {}
    if "status" in fields:
        kwargs["status"] = request.status
    if "order_index" in fields:
        kwargs["order_index"] = request.order_index

    try:
        view = service.update_topic(current_user.id, plan_id, plan_topic_id, **kwargs)
    except StudyPlanError as err:
        raise _map_study_plan_error(err) from err
    return StudyPlanTopicResponse.from_view(view)


@router.delete(
    "/{plan_id}/topics/{plan_topic_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove a topic from a study plan",
)
def remove_study_plan_topic(
    plan_id: uuid.UUID,
    plan_topic_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    service: StudyPlanService = Depends(get_study_plan_service),
) -> Response:
    try:
        service.remove_topic(current_user.id, plan_id, plan_topic_id)
    except StudyPlanError as err:
        raise _map_study_plan_error(err) from err
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ==============================================================================
# Planned Activities
# ==============================================================================


@router.post(
    "/{plan_id}/topics/{plan_topic_id}/activities",
    response_model=PlannedActivityResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Add a planned activity to a study plan topic",
)
def add_planned_activity(
    plan_id: uuid.UUID,
    plan_topic_id: uuid.UUID,
    request: PlannedActivityCreateRequest,
    current_user: User = Depends(get_current_user),
    service: StudyPlanService = Depends(get_study_plan_service),
) -> PlannedActivityResponse:
    try:
        view = service.add_activity(
            current_user.id,
            plan_id,
            plan_topic_id,
            activity_type=request.activity_type,
            activity_reference_id=request.activity_reference_id,
            week_number=request.week_number,
            estimated_minutes=request.estimated_minutes,
        )
    except StudyPlanError as err:
        raise _map_study_plan_error(err) from err
    return PlannedActivityResponse.from_view(view)


@router.patch(
    "/{plan_id}/activities/{activity_id}",
    response_model=PlannedActivityResponse,
    status_code=status.HTTP_200_OK,
    summary="Update or skip a planned activity",
)
def update_planned_activity(
    plan_id: uuid.UUID,
    activity_id: uuid.UUID,
    request: PlannedActivityUpdateRequest,
    current_user: User = Depends(get_current_user),
    service: StudyPlanService = Depends(get_study_plan_service),
) -> PlannedActivityResponse:
    fields = request.model_fields_set
    _require_non_null_patch_field(fields, "week_number", request.week_number)
    _require_non_null_patch_field(fields, "status", request.status)

    kwargs: dict[str, Any] = {}
    if "week_number" in fields:
        kwargs["week_number"] = request.week_number
    if "estimated_minutes" in fields:
        kwargs["estimated_minutes"] = request.estimated_minutes
    if "status" in fields:
        kwargs["status"] = request.status

    try:
        view = service.update_activity(current_user.id, plan_id, activity_id, **kwargs)
    except StudyPlanError as err:
        raise _map_study_plan_error(err) from err
    return PlannedActivityResponse.from_view(view)


@router.put(
    "/{plan_id}/activities/{activity_id}/completion",
    response_model=PlannedActivityResponse,
    status_code=status.HTTP_200_OK,
    summary="Set or clear candidate-reported completion for a planned activity",
)
def set_planned_activity_completion(
    plan_id: uuid.UUID,
    activity_id: uuid.UUID,
    request: PlannedActivityCompletionRequest,
    current_user: User = Depends(get_current_user),
    service: StudyPlanService = Depends(get_study_plan_service),
) -> PlannedActivityResponse:
    try:
        view = service.set_activity_completion(
            current_user.id,
            plan_id,
            activity_id,
            completed=request.completed,
        )
    except StudyPlanError as err:
        raise _map_study_plan_error(err) from err
    return PlannedActivityResponse.from_view(view)


@router.delete(
    "/{plan_id}/activities/{activity_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove a planned activity from a study plan",
)
def remove_planned_activity(
    plan_id: uuid.UUID,
    activity_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    service: StudyPlanService = Depends(get_study_plan_service),
) -> Response:
    try:
        service.remove_activity(current_user.id, plan_id, activity_id)
    except StudyPlanError as err:
        raise _map_study_plan_error(err) from err
    return Response(status_code=status.HTTP_204_NO_CONTENT)
