import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.dependencies.auth import get_current_user
from app.models.user import User
from app.schemas.practice_analytics import (
    DisciplineAnalyticsListResponse,
    DisciplineAnalyticsResponse,
    PracticeOverviewAnalyticsResponse,
    SubjectAnalyticsListResponse,
    SubjectAnalyticsResponse,
    TopicAnalyticsListResponse,
    TopicAnalyticsResponse,
    TopicObjectiveBreakdownResponse,
)
from app.services.practice_analytics_service import (
    PRACTICE_ANALYTICS_DISCLAIMERS,
    PracticeAnalyticsError,
    PracticeAnalyticsNotFoundError,
    PracticeAnalyticsService,
    PracticeAnalyticsValidationError,
)

router = APIRouter()

_SINCE_DOC = (
    "Optional UTC reporting-window start timestamp. Session counts filter "
    "PracticeSession.started_at >= since; attempt and evaluation metrics filter "
    "PracticeAttempt.submitted_at >= since; latest-item accuracy reflects the latest "
    "attempt per logical PracticeItem.identifier within the filtered window. "
    "Catalog availability counts always reflect the current active published catalog."
)


def _map_analytics_error(err: PracticeAnalyticsError) -> HTTPException:
    if isinstance(err, PracticeAnalyticsNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(err))
    if isinstance(err, PracticeAnalyticsValidationError):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(err)
        )
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="An internal practice analytics error occurred.",
    )


@router.get(
    "/overview",
    response_model=PracticeOverviewAnalyticsResponse,
    status_code=status.HTTP_200_OK,
    summary="Get candidate practice analytics overview",
    description=(
        "Returns candidate-scoped, read-only practice participation, session counts, "
        "objectively evaluated accuracy, segregated self-assessed completion, and active "
        "catalog availability. " + _SINCE_DOC
    ),
)
def get_practice_analytics_overview(
    discipline_id: uuid.UUID | None = Query(default=None),
    subject_id: uuid.UUID | None = Query(default=None),
    topic_id: uuid.UUID | None = Query(default=None),
    since: datetime | None = Query(default=None, description=_SINCE_DOC),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> PracticeOverviewAnalyticsResponse:
    service = PracticeAnalyticsService(db)
    try:
        view = service.get_overview(
            current_user.id,
            discipline_id=discipline_id,
            subject_id=subject_id,
            topic_id=topic_id,
            since=since,
        )
    except PracticeAnalyticsError as err:
        raise _map_analytics_error(err) from err
    return PracticeOverviewAnalyticsResponse.from_view(view)


@router.get(
    "/topics",
    response_model=TopicAnalyticsListResponse,
    status_code=status.HTTP_200_OK,
    summary="List topic-level practice analytics",
    description=(
        "Returns paginated topic-level practice metrics for the authenticated candidate. "
        + _SINCE_DOC
    ),
)
def list_topic_practice_analytics(
    response: Response,
    discipline_id: uuid.UUID | None = Query(default=None),
    subject_id: uuid.UUID | None = Query(default=None),
    only_attempted: bool = Query(default=False),
    since: datetime | None = Query(default=None, description=_SINCE_DOC),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TopicAnalyticsListResponse:
    service = PracticeAnalyticsService(db)
    try:
        items, total = service.list_topics(
            current_user.id,
            discipline_id=discipline_id,
            subject_id=subject_id,
            only_attempted=only_attempted,
            since=since,
            limit=limit,
            offset=offset,
        )
    except PracticeAnalyticsError as err:
        raise _map_analytics_error(err) from err

    response.headers["X-Total-Count"] = str(total)
    return TopicAnalyticsListResponse(
        items=[TopicAnalyticsResponse.from_view(item) for item in items],
        total=total,
        limit=limit,
        offset=offset,
        since=service._normalize_since(since),
        disclaimers=list(PRACTICE_ANALYTICS_DISCLAIMERS),
    )


@router.get(
    "/topics/{topic_id}",
    response_model=TopicObjectiveBreakdownResponse,
    status_code=status.HTTP_200_OK,
    summary="Get topic detail with learning-objective breakdown",
    description=(
        "Returns practice analytics for an active topic broken down by "
        "LearningObjective and unassigned items. Returns 404 if nonexistent or inactive. "
        + _SINCE_DOC
    ),
)
def get_topic_practice_analytics_detail(
    topic_id: uuid.UUID,
    since: datetime | None = Query(default=None, description=_SINCE_DOC),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TopicObjectiveBreakdownResponse:
    service = PracticeAnalyticsService(db)
    try:
        view = service.get_topic_detail(current_user.id, topic_id, since=since)
    except PracticeAnalyticsError as err:
        raise _map_analytics_error(err) from err
    return TopicObjectiveBreakdownResponse.from_view(view)


@router.get(
    "/disciplines",
    response_model=DisciplineAnalyticsListResponse,
    status_code=status.HTTP_200_OK,
    summary="List discipline-scoped practice analytics",
    description=(
        "Returns paginated practice analytics per engineering discipline, enriched with optional "
        "candidate discipline preferences. " + _SINCE_DOC
    ),
)
def list_discipline_practice_analytics(
    response: Response,
    since: datetime | None = Query(default=None, description=_SINCE_DOC),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> DisciplineAnalyticsListResponse:
    service = PracticeAnalyticsService(db)
    try:
        items, total = service.list_disciplines(
            current_user.id, since=since, limit=limit, offset=offset
        )
    except PracticeAnalyticsError as err:
        raise _map_analytics_error(err) from err
    response.headers["X-Total-Count"] = str(total)
    return DisciplineAnalyticsListResponse(
        items=[DisciplineAnalyticsResponse.from_view(item) for item in items],
        total=total,
        limit=limit,
        offset=offset,
        since=service._normalize_since(since),
        disclaimers=list(PRACTICE_ANALYTICS_DISCLAIMERS),
    )


@router.get(
    "/subjects",
    response_model=SubjectAnalyticsListResponse,
    status_code=status.HTTP_200_OK,
    summary="List subject-scoped practice analytics",
    description=(
        "Returns paginated practice analytics per engineering subject, optionally filtered by "
        "discipline_id. " + _SINCE_DOC
    ),
)
def list_subject_practice_analytics(
    response: Response,
    discipline_id: uuid.UUID | None = Query(default=None),
    since: datetime | None = Query(default=None, description=_SINCE_DOC),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SubjectAnalyticsListResponse:
    service = PracticeAnalyticsService(db)
    try:
        items, total = service.list_subjects(
            current_user.id,
            discipline_id=discipline_id,
            since=since,
            limit=limit,
            offset=offset,
        )
    except PracticeAnalyticsError as err:
        raise _map_analytics_error(err) from err
    response.headers["X-Total-Count"] = str(total)
    return SubjectAnalyticsListResponse(
        items=[SubjectAnalyticsResponse.from_view(item) for item in items],
        total=total,
        limit=limit,
        offset=offset,
        since=service._normalize_since(since),
        disclaimers=list(PRACTICE_ANALYTICS_DISCLAIMERS),
    )
