import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.dependencies.auth import get_current_user
from app.models.learning_content import LearningDifficulty
from app.models.practice import PracticeQuestionType, PracticeSessionStatus
from app.models.user import User
from app.schemas.practice import (
    PracticeAttemptSubmitRequest,
    PracticeItemListResponse,
    PracticeItemResponse,
    PracticeSessionCreateRequest,
    PracticeSessionListResponse,
    PracticeSessionResponse,
    PracticeSubmissionResponse,
)
from app.services.practice_service import (
    PracticeEmptySelectionError,
    PracticeIdempotencyConflictError,
    PracticeItemNotFoundError,
    PracticeItemNotPinnedError,
    PracticePayloadTooLargeError,
    PracticeService,
    PracticeServiceError,
    PracticeSessionNotFoundError,
    PracticeSessionStateError,
    PracticeSubmissionValidationError,
    PracticeTaxonomyError,
    PracticeTaxonomyNotFoundError,
)

router = APIRouter()


def _map_practice_error(err: PracticeServiceError) -> HTTPException:
    if isinstance(
        err,
        (
            PracticeItemNotFoundError,
            PracticeSessionNotFoundError,
            PracticeItemNotPinnedError,
            PracticeTaxonomyNotFoundError,
        ),
    ):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(err))
    if isinstance(err, (PracticeSessionStateError, PracticeIdempotencyConflictError)):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(err))
    if isinstance(err, PracticePayloadTooLargeError):
        return HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail=str(err)
        )
    if isinstance(
        err,
        (
            PracticeTaxonomyError,
            PracticeEmptySelectionError,
            PracticeSubmissionValidationError,
        ),
    ):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(err)
        )
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="An internal practice service error occurred.",
    )


@router.get(
    "/items",
    response_model=PracticeItemListResponse,
    status_code=status.HTTP_200_OK,
    summary="Discover eligible published practice items",
)
def list_practice_items(
    response: Response,
    discipline_id: uuid.UUID | None = Query(default=None),
    subject_id: uuid.UUID | None = Query(default=None),
    topic_id: uuid.UUID | None = Query(default=None),
    learning_objective_id: uuid.UUID | None = Query(default=None),
    skill_id: uuid.UUID | None = Query(default=None),
    question_type: PracticeQuestionType | None = Query(default=None),
    difficulty: LearningDifficulty | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PracticeItemListResponse:
    service = PracticeService(db)
    try:
        items, total = service.list_published_items(
            discipline_id=discipline_id,
            subject_id=subject_id,
            topic_id=topic_id,
            learning_objective_id=learning_objective_id,
            skill_id=skill_id,
            question_type=question_type,
            difficulty=difficulty,
            limit=limit,
            offset=offset,
        )
    except PracticeServiceError as err:
        raise _map_practice_error(err) from err

    response.headers["X-Total-Count"] = str(total)
    return PracticeItemListResponse(
        items=[PracticeItemResponse.from_view(item) for item in items],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/sessions",
    response_model=PracticeSessionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Initialize a candidate practice session",
)
def initialize_practice_session(
    request: PracticeSessionCreateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PracticeSessionResponse:
    service = PracticeService(db)
    try:
        session_view = service.initialize_session(
            current_user.id,
            practice_item_ids=request.practice_item_ids,
            discipline_id=request.discipline_id,
            subject_id=request.subject_id,
            topic_id=request.topic_id,
            learning_objective_id=request.learning_objective_id,
            question_type=request.question_type,
            difficulty=request.difficulty,
            title=request.title,
            limit=request.limit if request.limit is not None else 10,
        )
    except PracticeServiceError as err:
        raise _map_practice_error(err) from err

    return PracticeSessionResponse.from_view(session_view)


@router.get(
    "/sessions",
    response_model=PracticeSessionListResponse,
    status_code=status.HTTP_200_OK,
    summary="List candidate practice sessions",
)
def list_practice_sessions(
    response: Response,
    status_filter: PracticeSessionStatus | None = Query(default=None, alias="status"),
    topic_id: uuid.UUID | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PracticeSessionListResponse:
    service = PracticeService(db)
    try:
        sessions, total = service.list_sessions(
            current_user.id,
            status=status_filter,
            topic_id=topic_id,
            limit=limit,
            offset=offset,
        )
    except PracticeServiceError as err:
        raise _map_practice_error(err) from err

    response.headers["X-Total-Count"] = str(total)
    return PracticeSessionListResponse(
        items=[PracticeSessionResponse.from_view(s) for s in sessions],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/sessions/{session_id}",
    response_model=PracticeSessionResponse,
    status_code=status.HTTP_200_OK,
    summary="Get or resume a candidate practice session",
)
def get_practice_session(
    session_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PracticeSessionResponse:
    service = PracticeService(db)
    try:
        session_view = service.get_session(current_user.id, session_id)
    except PracticeServiceError as err:
        raise _map_practice_error(err) from err

    return PracticeSessionResponse.from_view(session_view)


@router.post(
    "/sessions/{session_id}/items/{item_id}/attempts",
    response_model=PracticeSubmissionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Submit and synchronously evaluate a practice attempt",
)
def submit_practice_attempt(
    session_id: uuid.UUID,
    item_id: uuid.UUID,
    request: PracticeAttemptSubmitRequest,
    response: Response,
    header_idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PracticeSubmissionResponse:
    if (
        header_idempotency_key is not None
        and request.idempotency_key is not None
        and header_idempotency_key.strip() != request.idempotency_key.strip()
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Conflicting idempotency keys provided in header and request body.",
        )

    effective_key = (
        request.idempotency_key
        if request.idempotency_key is not None
        else header_idempotency_key
    )

    service = PracticeService(db)
    try:
        result = service.submit_attempt(
            current_user.id,
            session_id,
            item_id,
            request.response_payload,
            idempotency_key=effective_key,
        )
    except PracticeServiceError as err:
        raise _map_practice_error(err) from err

    if result.idempotent_replay:
        response.status_code = status.HTTP_200_OK
    else:
        response.status_code = status.HTTP_201_CREATED

    return PracticeSubmissionResponse.from_result(result)


@router.post(
    "/sessions/{session_id}/complete",
    response_model=PracticeSessionResponse,
    status_code=status.HTTP_200_OK,
    summary="Complete a practice session",
)
def complete_practice_session(
    session_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PracticeSessionResponse:
    service = PracticeService(db)
    try:
        session_view = service.complete_session(current_user.id, session_id)
    except PracticeServiceError as err:
        raise _map_practice_error(err) from err

    return PracticeSessionResponse.from_view(session_view)


@router.post(
    "/sessions/{session_id}/abandon",
    response_model=PracticeSessionResponse,
    status_code=status.HTTP_200_OK,
    summary="Abandon a practice session",
)
def abandon_practice_session(
    session_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PracticeSessionResponse:
    service = PracticeService(db)
    try:
        session_view = service.abandon_session(current_user.id, session_id)
    except PracticeServiceError as err:
        raise _map_practice_error(err) from err

    return PracticeSessionResponse.from_view(session_view)
