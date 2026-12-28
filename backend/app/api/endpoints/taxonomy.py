import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.dependencies.auth import get_current_user
from app.models.user import User
from app.schemas.taxonomy import (
    DisciplineResponse,
    SubjectResponse,
    TopicDetailResponse,
    TopicMappingsResponse,
    TopicPrerequisiteResponse,
    TopicSummaryResponse,
)
from app.services.taxonomy_service import TaxonomyNotFoundError, TaxonomyService

router = APIRouter()


@router.get(
    "/disciplines",
    response_model=list[DisciplineResponse],
    status_code=status.HTTP_200_OK,
    summary="List active engineering disciplines",
)
def list_disciplines(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[DisciplineResponse]:
    service = TaxonomyService(db)
    return service.list_disciplines()


@router.get(
    "/subjects",
    response_model=list[SubjectResponse],
    status_code=status.HTTP_200_OK,
    summary="List active subjects, optionally filtered by discipline",
)
def list_subjects(
    discipline_id: uuid.UUID | None = Query(
        default=None,
        description="Optional engineering discipline ID to filter subjects",
    ),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[SubjectResponse]:
    service = TaxonomyService(db)
    try:
        return service.list_subjects(discipline_id=discipline_id)
    except TaxonomyNotFoundError as err:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(err),
        ) from err


@router.get(
    "/topics",
    response_model=list[TopicSummaryResponse],
    status_code=status.HTTP_200_OK,
    summary="List active topics, optionally filtered by discipline, subject, or skill",
)
def list_topics(
    discipline_id: uuid.UUID | None = Query(
        default=None,
        description="Optional engineering discipline ID filter",
    ),
    subject_id: uuid.UUID | None = Query(
        default=None,
        description="Optional subject ID filter",
    ),
    skill_id: uuid.UUID | None = Query(
        default=None,
        description="Optional canonical skill ID filter",
    ),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[TopicSummaryResponse]:
    service = TaxonomyService(db)
    try:
        return service.list_topics(
            discipline_id=discipline_id,
            subject_id=subject_id,
            skill_id=skill_id,
        )
    except TaxonomyNotFoundError as err:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(err),
        ) from err


@router.get(
    "/topics/{topic_id}",
    response_model=TopicDetailResponse,
    status_code=status.HTTP_200_OK,
    summary="Get topic details",
)
def get_topic_detail(
    topic_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TopicDetailResponse:
    service = TaxonomyService(db)
    try:
        return service.get_topic_detail(topic_id)
    except TaxonomyNotFoundError as err:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(err),
        ) from err


@router.get(
    "/topics/{topic_id}/prerequisites",
    response_model=list[TopicPrerequisiteResponse],
    status_code=status.HTTP_200_OK,
    summary="Get topic prerequisites",
)
def get_topic_prerequisites(
    topic_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[TopicPrerequisiteResponse]:
    service = TaxonomyService(db)
    try:
        return service.get_topic_prerequisites(topic_id)
    except TaxonomyNotFoundError as err:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(err),
        ) from err


@router.get(
    "/topics/{topic_id}/mappings",
    response_model=TopicMappingsResponse,
    status_code=status.HTTP_200_OK,
    summary="Get existing Skill and Competency mappings for a topic",
)
def get_topic_mappings(
    topic_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TopicMappingsResponse:
    service = TaxonomyService(db)
    try:
        return service.get_topic_mappings(topic_id)
    except TaxonomyNotFoundError as err:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(err),
        ) from err
