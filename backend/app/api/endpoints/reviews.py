import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.dependencies.auth import require_reviewer
from app.models.evaluation import ReviewAssignmentStatus
from app.models.user import User
from app.schemas.review import (
    ManualReviewDraftCreate,
    ManualReviewDraftUpdate,
    ManualReviewResponse,
    ManualReviewSubmitResponse,
    ReviewClaimResponse,
    ReviewerAccessResponse,
    ReviewQueueFilters,
    ReviewQueueResponse,
    ReviewTaskWorkspaceResponse,
)
from app.services.review_service import (
    ReviewConflictError,
    ReviewService,
    ReviewTaskNotFoundError,
    ReviewValidationError,
)

router = APIRouter()


@router.get(
    "/me",
    response_model=ReviewerAccessResponse,
    summary="Verify reviewer authorization",
    description=(
        "Minimal authenticated route scaffolding verifying that the caller is an "
        "active user holding a reviewer or admin role."
    ),
)
def get_reviewer_access(
    current_reviewer: User = Depends(require_reviewer),
) -> ReviewerAccessResponse:
    """Return reviewer identity and authorization confirmation."""
    return ReviewerAccessResponse(
        reviewer_id=current_reviewer.id,
        role=current_reviewer.role,
        authorized=True,
    )


@router.get(
    "/tasks",
    response_model=ReviewQueueResponse,
    summary="List manual review queue tasks",
    description=(
        "Lists pending manual and semi-automated task evaluations from the latest "
        "evaluation run per attempt currently awaiting manual review."
    ),
)
def list_review_queue(
    assignment_status: ReviewAssignmentStatus | None = Query(default=None),
    assessment_definition_id: uuid.UUID | None = Query(default=None),
    mine_only: bool = Query(default=False),
    limit: int = Query(default=20),
    offset: int = Query(default=0),
    current_reviewer: User = Depends(require_reviewer),
    db: Session = Depends(get_db),
) -> ReviewQueueResponse:
    """Return paginated manual review queue items for authorized reviewers."""
    try:
        filters = ReviewQueueFilters(
            assignment_status=assignment_status,
            assessment_definition_id=assessment_definition_id,
            mine_only=mine_only,
            limit=limit,
            offset=offset,
        )
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=exc.errors(),
        ) from exc

    service = ReviewService(db)
    return service.list_queue(reviewer_id=current_reviewer.id, filters=filters)


@router.get(
    "/tasks/{task_evaluation_id}",
    response_model=ReviewTaskWorkspaceResponse,
    summary="Get reviewer task workspace",
    description=(
        "Returns sanitized task prompt, candidate submission snapshot, rubric criteria, "
        "allowlisted reviewer instructions, read-only automated results, and the caller's "
        "own draft/submitted review history."
    ),
)
def get_review_task_workspace(
    task_evaluation_id: uuid.UUID,
    current_reviewer: User = Depends(require_reviewer),
    db: Session = Depends(get_db),
) -> ReviewTaskWorkspaceResponse:
    """Return reviewer workspace for a pending manual review task."""
    service = ReviewService(db)
    try:
        return service.get_workspace(
            task_evaluation_id=task_evaluation_id,
            reviewer_id=current_reviewer.id,
        )
    except ReviewTaskNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc


@router.post(
    "/tasks/{task_evaluation_id}/claim",
    response_model=ReviewClaimResponse,
    status_code=status.HTTP_200_OK,
    summary="Claim a task evaluation for manual review",
    description=(
        "Atomically claims an unassigned pending manual review task for the "
        "authenticated reviewer. Re-claiming by the same reviewer is idempotent."
    ),
)
def claim_review_task(
    task_evaluation_id: uuid.UUID,
    current_reviewer: User = Depends(require_reviewer),
    db: Session = Depends(get_db),
) -> ReviewClaimResponse:
    """Claim an eligible task evaluation for manual review."""
    service = ReviewService(db)
    try:
        return service.claim_task(
            task_evaluation_id=task_evaluation_id,
            reviewer_id=current_reviewer.id,
        )
    except ReviewTaskNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except ReviewConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc


@router.post(
    "/tasks/{task_evaluation_id}/drafts",
    response_model=ManualReviewResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a manual review draft",
    description=(
        "Creates a single active DRAFT manual review for a task evaluation already "
        "claimed by the authenticated reviewer."
    ),
)
def create_review_draft(
    task_evaluation_id: uuid.UUID,
    payload: ManualReviewDraftCreate,
    current_reviewer: User = Depends(require_reviewer),
    db: Session = Depends(get_db),
) -> ManualReviewResponse:
    """Create a new manual review draft for a claimed task evaluation."""
    service = ReviewService(db)
    try:
        return service.create_draft(
            task_evaluation_id=task_evaluation_id,
            reviewer_id=current_reviewer.id,
            payload=payload,
        )
    except ReviewTaskNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except ReviewConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except ReviewValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc


@router.patch(
    "/drafts/{review_id}",
    response_model=ManualReviewResponse,
    status_code=status.HTTP_200_OK,
    summary="Update a manual review draft",
    description=(
        "Partially updates an active DRAFT manual review owned by the caller. "
        "Supplied criterion_reviews replaces the complete draft criterion set."
    ),
)
def update_review_draft(
    review_id: uuid.UUID,
    payload: ManualReviewDraftUpdate,
    current_reviewer: User = Depends(require_reviewer),
    db: Session = Depends(get_db),
) -> ManualReviewResponse:
    """Partially update an active manual review draft."""
    service = ReviewService(db)
    try:
        return service.update_draft(
            review_id=review_id,
            reviewer_id=current_reviewer.id,
            payload=payload,
        )
    except ReviewTaskNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except ReviewConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except ReviewValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc


@router.post(
    "/drafts/{review_id}/submit",
    response_model=ManualReviewSubmitResponse,
    status_code=status.HTTP_200_OK,
    summary="Submit a manual review draft",
    description=(
        "Atomically submits a DRAFT manual review, finalizes the task evaluation, "
        "and completes the evaluation run and attempt if all tasks are complete. "
        "Repeated submission by the owning reviewer is idempotent."
    ),
)
def submit_review_draft(
    review_id: uuid.UUID,
    current_reviewer: User = Depends(require_reviewer),
    db: Session = Depends(get_db),
) -> ManualReviewSubmitResponse:
    """Submit an active manual review draft and finalize task/run state."""
    service = ReviewService(db)
    try:
        return service.submit_review(
            review_id=review_id,
            reviewer_id=current_reviewer.id,
        )
    except ReviewTaskNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except ReviewConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except ReviewValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
