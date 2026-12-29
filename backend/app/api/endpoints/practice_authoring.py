import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.dependencies.auth import require_admin
from app.models.learning_content import ContentStatus
from app.models.practice import PracticeQuestionType
from app.models.user import User
from app.schemas.practice_authoring import (
    PracticeItemAuthorCreateRequest,
    PracticeItemAuthorListResponse,
    PracticeItemAuthorResponse,
    PracticeItemAuthorUpdateRequest,
)
from app.services.practice_authoring_service import (
    PracticeAuthoringConflictError,
    PracticeAuthoringError,
    PracticeAuthoringNotFoundError,
    PracticeAuthoringService,
    PracticeAuthoringValidationError,
)

router = APIRouter()


def _map_authoring_error(err: PracticeAuthoringError) -> HTTPException:
    if isinstance(err, PracticeAuthoringNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(err))
    if isinstance(err, PracticeAuthoringConflictError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(err))
    if isinstance(err, PracticeAuthoringValidationError):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(err)
        )
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="An internal practice authoring error occurred.",
    )


@router.post(
    "/items",
    response_model=PracticeItemAuthorResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create draft practice item (v1)",
)
def create_draft_practice_item(
    request: PracticeItemAuthorCreateRequest,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> PracticeItemAuthorResponse:
    service = PracticeAuthoringService(db)
    try:
        view = service.create_draft_item(
            identifier=request.identifier,
            topic_id=request.topic_id,
            learning_objective_id=request.learning_objective_id,
            question_type=request.question_type,
            title=request.title,
            prompt_markdown=request.prompt_markdown,
            hint_markdown=request.hint_markdown,
            difficulty=request.difficulty,
            estimated_minutes=request.estimated_minutes,
            candidate_payload=request.candidate_payload,
            evaluator_config=request.evaluator_config,
            explanation_markdown=request.explanation_markdown,
            author=current_admin,
        )
    except PracticeAuthoringError as err:
        raise _map_authoring_error(err) from err
    return PracticeItemAuthorResponse.from_view(view)


@router.get(
    "/items",
    response_model=PracticeItemAuthorListResponse,
    status_code=status.HTTP_200_OK,
    summary="List authored practice items",
)
def list_authored_practice_items(
    response: Response,
    identifier: str | None = Query(default=None),
    status_filter: ContentStatus | None = Query(default=None, alias="status"),
    topic_id: uuid.UUID | None = Query(default=None),
    question_type: PracticeQuestionType | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> PracticeItemAuthorListResponse:
    service = PracticeAuthoringService(db)
    try:
        items, total = service.list_items(
            identifier=identifier,
            status=status_filter,
            topic_id=topic_id,
            question_type=question_type,
            limit=limit,
            offset=offset,
        )
    except PracticeAuthoringError as err:
        raise _map_authoring_error(err) from err

    response.headers["X-Total-Count"] = str(total)
    return PracticeItemAuthorListResponse(
        items=[PracticeItemAuthorResponse.from_view(item) for item in items],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/items/{item_id}",
    response_model=PracticeItemAuthorResponse,
    status_code=status.HTTP_200_OK,
    summary="Get full authoring view of a practice item",
)
def get_authored_practice_item(
    item_id: uuid.UUID,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> PracticeItemAuthorResponse:
    service = PracticeAuthoringService(db)
    try:
        view = service.get_item(item_id)
    except PracticeAuthoringError as err:
        raise _map_authoring_error(err) from err
    return PracticeItemAuthorResponse.from_view(view)


@router.patch(
    "/items/{item_id}",
    response_model=PracticeItemAuthorResponse,
    status_code=status.HTTP_200_OK,
    summary="Update a draft practice item",
)
def update_draft_practice_item(
    item_id: uuid.UUID,
    request: PracticeItemAuthorUpdateRequest,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> PracticeItemAuthorResponse:
    service = PracticeAuthoringService(db)
    try:
        view = service.update_draft_item(
            item_id,
            topic_id=request.topic_id,
            learning_objective_id=request.learning_objective_id,
            clear_learning_objective=request.clear_learning_objective,
            question_type=request.question_type,
            title=request.title,
            prompt_markdown=request.prompt_markdown,
            hint_markdown=request.hint_markdown,
            clear_hint=request.clear_hint,
            difficulty=request.difficulty,
            estimated_minutes=request.estimated_minutes,
            clear_estimated_minutes=request.clear_estimated_minutes,
            candidate_payload=request.candidate_payload,
            evaluator_config=request.evaluator_config,
            explanation_markdown=request.explanation_markdown,
            clear_explanation=request.clear_explanation,
        )
    except PracticeAuthoringError as err:
        raise _map_authoring_error(err) from err
    return PracticeItemAuthorResponse.from_view(view)


@router.post(
    "/items/{item_id}/revise",
    response_model=PracticeItemAuthorResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create next draft revision from a published practice item",
)
def revise_practice_item(
    item_id: uuid.UUID,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> PracticeItemAuthorResponse:
    service = PracticeAuthoringService(db)
    try:
        view = service.revise_item(item_id, author=current_admin)
    except PracticeAuthoringError as err:
        raise _map_authoring_error(err) from err
    return PracticeItemAuthorResponse.from_view(view)


@router.post(
    "/items/{item_id}/publish",
    response_model=PracticeItemAuthorResponse,
    status_code=status.HTTP_200_OK,
    summary="Publish a draft practice item",
)
def publish_practice_item(
    item_id: uuid.UUID,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> PracticeItemAuthorResponse:
    service = PracticeAuthoringService(db)
    try:
        view = service.publish_item(item_id)
    except PracticeAuthoringError as err:
        raise _map_authoring_error(err) from err
    return PracticeItemAuthorResponse.from_view(view)


@router.post(
    "/items/{item_id}/archive",
    response_model=PracticeItemAuthorResponse,
    status_code=status.HTTP_200_OK,
    summary="Archive a published practice item",
)
def archive_practice_item(
    item_id: uuid.UUID,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> PracticeItemAuthorResponse:
    service = PracticeAuthoringService(db)
    try:
        view = service.archive_item(item_id)
    except PracticeAuthoringError as err:
        raise _map_authoring_error(err) from err
    return PracticeItemAuthorResponse.from_view(view)
