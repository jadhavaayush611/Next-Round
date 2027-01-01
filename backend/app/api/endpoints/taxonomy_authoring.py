import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.dependencies.auth import require_admin
from app.models.user import User
from app.schemas.taxonomy import (
    DisciplineCreate,
    DisciplineResponse,
    DisciplineSubjectAttach,
    DisciplineSubjectUpdate,
    DisciplineUpdate,
    LearningObjectiveCreate,
    LearningObjectiveResponse,
    LearningObjectiveUpdate,
    SubjectCreate,
    SubjectResponse,
    SubjectUpdate,
    TopicCreate,
    TopicDetailResponse,
    TopicPrerequisiteCreate,
    TopicPrerequisiteResponse,
    TopicSkillAttach,
    TopicSummaryResponse,
    TopicUpdate,
)
from app.services.taxonomy_service import (
    PrerequisiteConflictError,
    PrerequisiteCycleError,
    PrerequisiteValidationError,
    TaxonomyConflictError,
    TaxonomyError,
    TaxonomyNotFoundError,
    TaxonomyService,
    TaxonomyValidationError,
)

router = APIRouter()


def _map_taxonomy_error(err: TaxonomyError) -> HTTPException:
    if isinstance(err, TaxonomyNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(err))
    if isinstance(
        err,
        (
            TaxonomyConflictError,
            PrerequisiteConflictError,
            PrerequisiteCycleError,
        ),
    ):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(err))
    if isinstance(err, (TaxonomyValidationError, PrerequisiteValidationError)):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(err)
        )
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="An internal taxonomy service error occurred.",
    )


# ----------------------------------------------------------------------
# Engineering Disciplines
# ----------------------------------------------------------------------


@router.post(
    "/disciplines",
    response_model=DisciplineResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create engineering discipline",
)
def create_discipline(
    payload: DisciplineCreate,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> DisciplineResponse:
    service = TaxonomyService(db)
    try:
        return service.create_discipline(payload)
    except TaxonomyError as err:
        raise _map_taxonomy_error(err) from err


@router.get(
    "/disciplines",
    response_model=list[DisciplineResponse],
    status_code=status.HTTP_200_OK,
    summary="List all engineering disciplines (admin)",
)
def list_disciplines_admin(
    response: Response,
    include_inactive: bool = Query(default=True),
    search: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[DisciplineResponse]:
    service = TaxonomyService(db)
    try:
        items, total = service.list_disciplines(
            include_inactive=include_inactive,
            search=search,
            limit=limit,
            offset=offset,
        )
    except TaxonomyError as err:
        raise _map_taxonomy_error(err) from err
    response.headers["X-Total-Count"] = str(total)
    return items


@router.get(
    "/disciplines/{discipline_id}",
    response_model=DisciplineResponse,
    status_code=status.HTTP_200_OK,
    summary="Get engineering discipline by ID (admin)",
)
def get_discipline_admin(
    discipline_id: uuid.UUID,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> DisciplineResponse:
    service = TaxonomyService(db)
    try:
        return service.get_discipline(discipline_id)
    except TaxonomyError as err:
        raise _map_taxonomy_error(err) from err


@router.patch(
    "/disciplines/{discipline_id}",
    response_model=DisciplineResponse,
    status_code=status.HTTP_200_OK,
    summary="Update engineering discipline",
)
def update_discipline(
    discipline_id: uuid.UUID,
    payload: DisciplineUpdate,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> DisciplineResponse:
    service = TaxonomyService(db)
    try:
        return service.update_discipline(discipline_id, payload)
    except TaxonomyError as err:
        raise _map_taxonomy_error(err) from err


# ----------------------------------------------------------------------
# Subjects & Discipline-Subject Associations
# ----------------------------------------------------------------------


@router.post(
    "/subjects",
    response_model=SubjectResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create subject",
)
def create_subject(
    payload: SubjectCreate,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> SubjectResponse:
    service = TaxonomyService(db)
    try:
        return service.create_subject(payload)
    except TaxonomyError as err:
        raise _map_taxonomy_error(err) from err


@router.get(
    "/subjects",
    response_model=list[SubjectResponse],
    status_code=status.HTTP_200_OK,
    summary="List all subjects (admin)",
)
def list_subjects_admin(
    response: Response,
    discipline_id: uuid.UUID | None = Query(default=None),
    include_inactive: bool = Query(default=True),
    search: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[SubjectResponse]:
    service = TaxonomyService(db)
    try:
        items, total = service.list_subjects(
            discipline_id=discipline_id,
            include_inactive=include_inactive,
            search=search,
            limit=limit,
            offset=offset,
        )
    except TaxonomyError as err:
        raise _map_taxonomy_error(err) from err
    response.headers["X-Total-Count"] = str(total)
    return items


@router.get(
    "/subjects/{subject_id}",
    response_model=SubjectResponse,
    status_code=status.HTTP_200_OK,
    summary="Get subject by ID (admin)",
)
def get_subject_admin(
    subject_id: uuid.UUID,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> SubjectResponse:
    service = TaxonomyService(db)
    try:
        return service.get_subject(subject_id)
    except TaxonomyError as err:
        raise _map_taxonomy_error(err) from err


@router.patch(
    "/subjects/{subject_id}",
    response_model=SubjectResponse,
    status_code=status.HTTP_200_OK,
    summary="Update subject",
)
def update_subject(
    subject_id: uuid.UUID,
    payload: SubjectUpdate,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> SubjectResponse:
    service = TaxonomyService(db)
    try:
        return service.update_subject(subject_id, payload)
    except TaxonomyError as err:
        raise _map_taxonomy_error(err) from err


@router.post(
    "/disciplines/{discipline_id}/subjects",
    response_model=SubjectResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Attach subject to engineering discipline",
)
def attach_subject_to_discipline(
    discipline_id: uuid.UUID,
    payload: DisciplineSubjectAttach,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> SubjectResponse:
    service = TaxonomyService(db)
    try:
        return service.attach_subject_to_discipline(discipline_id, payload)
    except TaxonomyError as err:
        raise _map_taxonomy_error(err) from err


@router.patch(
    "/disciplines/{discipline_id}/subjects/{subject_id}",
    response_model=SubjectResponse,
    status_code=status.HTTP_200_OK,
    summary="Update discipline-subject ordering or core flag",
)
def update_discipline_subject_link(
    discipline_id: uuid.UUID,
    subject_id: uuid.UUID,
    payload: DisciplineSubjectUpdate,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> SubjectResponse:
    service = TaxonomyService(db)
    try:
        return service.update_discipline_subject_link(
            discipline_id, subject_id, payload
        )
    except TaxonomyError as err:
        raise _map_taxonomy_error(err) from err


@router.delete(
    "/disciplines/{discipline_id}/subjects/{subject_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Detach subject from engineering discipline",
)
def detach_subject_from_discipline(
    discipline_id: uuid.UUID,
    subject_id: uuid.UUID,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> None:
    service = TaxonomyService(db)
    try:
        service.detach_subject_from_discipline(discipline_id, subject_id)
    except TaxonomyError as err:
        raise _map_taxonomy_error(err) from err


# ----------------------------------------------------------------------
# Topics, Topic-Skill & Prerequisite Associations
# ----------------------------------------------------------------------


@router.post(
    "/topics",
    response_model=TopicDetailResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create topic under subject",
)
def create_topic(
    payload: TopicCreate,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> TopicDetailResponse:
    service = TaxonomyService(db)
    try:
        return service.create_topic(payload)
    except TaxonomyError as err:
        raise _map_taxonomy_error(err) from err


@router.get(
    "/topics",
    response_model=list[TopicSummaryResponse],
    status_code=status.HTTP_200_OK,
    summary="List all topics (admin)",
)
def list_topics_admin(
    response: Response,
    discipline_id: uuid.UUID | None = Query(default=None),
    subject_id: uuid.UUID | None = Query(default=None),
    skill_id: uuid.UUID | None = Query(default=None),
    include_inactive: bool = Query(default=True),
    search: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[TopicSummaryResponse]:
    service = TaxonomyService(db)
    try:
        items, total = service.list_topics(
            discipline_id=discipline_id,
            subject_id=subject_id,
            skill_id=skill_id,
            include_inactive=include_inactive,
            search=search,
            limit=limit,
            offset=offset,
        )
    except TaxonomyError as err:
        raise _map_taxonomy_error(err) from err
    response.headers["X-Total-Count"] = str(total)
    return items


@router.get(
    "/topics/{topic_id}",
    response_model=TopicDetailResponse,
    status_code=status.HTTP_200_OK,
    summary="Get topic detail (admin)",
)
def get_topic_admin(
    topic_id: uuid.UUID,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> TopicDetailResponse:
    service = TaxonomyService(db)
    try:
        return service.get_topic_detail(topic_id, include_inactive=True)
    except TaxonomyError as err:
        raise _map_taxonomy_error(err) from err


@router.patch(
    "/topics/{topic_id}",
    response_model=TopicDetailResponse,
    status_code=status.HTTP_200_OK,
    summary="Update topic",
)
def update_topic(
    topic_id: uuid.UUID,
    payload: TopicUpdate,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> TopicDetailResponse:
    service = TaxonomyService(db)
    try:
        return service.update_topic(topic_id, payload)
    except TaxonomyError as err:
        raise _map_taxonomy_error(err) from err


@router.post(
    "/topics/{topic_id}/skills",
    response_model=TopicDetailResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Attach canonical skill to topic",
)
def attach_skill_to_topic(
    topic_id: uuid.UUID,
    payload: TopicSkillAttach,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> TopicDetailResponse:
    service = TaxonomyService(db)
    try:
        return service.attach_skill_to_topic(topic_id, payload)
    except TaxonomyError as err:
        raise _map_taxonomy_error(err) from err


@router.delete(
    "/topics/{topic_id}/skills/{skill_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Detach canonical skill from topic",
)
def detach_skill_from_topic(
    topic_id: uuid.UUID,
    skill_id: uuid.UUID,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> None:
    service = TaxonomyService(db)
    try:
        service.detach_skill_from_topic(topic_id, skill_id)
    except TaxonomyError as err:
        raise _map_taxonomy_error(err) from err


@router.post(
    "/topics/{topic_id}/prerequisites",
    response_model=TopicPrerequisiteResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Add topic prerequisite edge",
)
def add_topic_prerequisite(
    topic_id: uuid.UUID,
    payload: TopicPrerequisiteCreate,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> TopicPrerequisiteResponse:
    service = TaxonomyService(db)
    try:
        return service.add_topic_prerequisite_response(topic_id, payload)
    except TaxonomyError as err:
        raise _map_taxonomy_error(err) from err


@router.delete(
    "/topics/{topic_id}/prerequisites/{prerequisite_topic_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove topic prerequisite edge",
)
def remove_topic_prerequisite(
    topic_id: uuid.UUID,
    prerequisite_topic_id: uuid.UUID,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> None:
    service = TaxonomyService(db)
    try:
        service.remove_topic_prerequisite(topic_id, prerequisite_topic_id)
    except TaxonomyError as err:
        raise _map_taxonomy_error(err) from err


# ----------------------------------------------------------------------
# Learning Objectives
# ----------------------------------------------------------------------


@router.post(
    "/learning-objectives",
    response_model=LearningObjectiveResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create learning objective under topic",
)
def create_learning_objective(
    payload: LearningObjectiveCreate,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> LearningObjectiveResponse:
    service = TaxonomyService(db)
    try:
        return service.create_learning_objective(payload)
    except TaxonomyError as err:
        raise _map_taxonomy_error(err) from err


@router.get(
    "/learning-objectives",
    response_model=list[LearningObjectiveResponse],
    status_code=status.HTTP_200_OK,
    summary="List learning objectives (admin)",
)
def list_learning_objectives_admin(
    response: Response,
    topic_id: uuid.UUID | None = Query(default=None),
    competency_id: uuid.UUID | None = Query(default=None),
    include_inactive: bool = Query(default=True),
    search: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[LearningObjectiveResponse]:
    service = TaxonomyService(db)
    try:
        items, total = service.list_learning_objectives(
            topic_id=topic_id,
            competency_id=competency_id,
            include_inactive=include_inactive,
            search=search,
            limit=limit,
            offset=offset,
        )
    except TaxonomyError as err:
        raise _map_taxonomy_error(err) from err
    response.headers["X-Total-Count"] = str(total)
    return items


@router.get(
    "/learning-objectives/{objective_id}",
    response_model=LearningObjectiveResponse,
    status_code=status.HTTP_200_OK,
    summary="Get learning objective by ID (admin)",
)
def get_learning_objective_admin(
    objective_id: uuid.UUID,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> LearningObjectiveResponse:
    service = TaxonomyService(db)
    try:
        return service.get_learning_objective(objective_id)
    except TaxonomyError as err:
        raise _map_taxonomy_error(err) from err


@router.patch(
    "/learning-objectives/{objective_id}",
    response_model=LearningObjectiveResponse,
    status_code=status.HTTP_200_OK,
    summary="Update learning objective",
)
def update_learning_objective(
    objective_id: uuid.UUID,
    payload: LearningObjectiveUpdate,
    current_admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> LearningObjectiveResponse:
    service = TaxonomyService(db)
    try:
        return service.update_learning_objective(objective_id, payload)
    except TaxonomyError as err:
        raise _map_taxonomy_error(err) from err
