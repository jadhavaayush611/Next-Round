import uuid
from datetime import UTC, datetime, timedelta, timezone

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.core.security import create_access_token
from app.models.assessment_task import TaskType
from app.models.evaluation import (
    CriterionDetermination,
    EvaluationRunStatus,
    ManualReviewStatus,
    ParticipationStatus,
    ReviewAssignmentStatus,
)
from app.models.evaluation_rubric import EvaluationMode
from app.models.user import User
from app.schemas.evaluation_result import (
    CriterionResultResponse,
    TaskEvaluationResultResponse,
)
from app.schemas.review import (
    CriterionReviewInput,
    ManualReviewDraftCreate,
    ManualReviewDraftUpdate,
    ManualReviewResponse,
    ManualReviewSubmitResponse,
    ReviewClaimResponse,
    ReviewCriterionDefinitionResponse,
    ReviewCriterionReviewResponse,
    ReviewerAccessResponse,
    ReviewQueueFilters,
    ReviewQueueItemResponse,
    ReviewQueueResponse,
    ReviewTaskWorkspaceResponse,
)


def _create_user_with_role(
    client: TestClient,
    db: Session,
    email: str,
    role: str = "user",
    is_active: bool = True,
) -> tuple[User, dict[str, str]]:
    """Register a user via auth API, optionally update role/is_active, and return user + auth headers."""
    reg_res = client.post(
        "/api/v1/auth/register",
        json={
            "email": email,
            "password": "Password123!",
            "name": f"User {role}",
        },
    )
    assert reg_res.status_code == status.HTTP_201_CREATED, reg_res.text
    user = db.query(User).filter(User.email == email).first()
    assert user is not None

    if role != "user":
        user.role = role
    if not is_active:
        user.is_active = False
    if role != "user" or not is_active:
        db.commit()
        db.refresh(user)

    token = create_access_token(subject=user.id)
    return user, {"Authorization": f"Bearer {token}"}


# ==============================================================================
# Reviewer Authorization Tests (via /api/v1/reviews/me)
# ==============================================================================


def test_reviewer_role_allowed(client: TestClient, db: Session) -> None:
    user, headers = _create_user_with_role(
        client, db, "reviewer@nextround.in", role="reviewer"
    )
    response = client.get("/api/v1/reviews/me", headers=headers)
    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert data["reviewer_id"] == str(user.id)
    assert data["role"] == "reviewer"
    assert data["authorized"] is True


def test_admin_role_allowed(client: TestClient, db: Session) -> None:
    user, headers = _create_user_with_role(
        client, db, "admin_reviewer@nextround.in", role="admin"
    )
    response = client.get("/api/v1/reviews/me", headers=headers)
    assert response.status_code == status.HTTP_200_OK
    data = response.json()
    assert data["reviewer_id"] == str(user.id)
    assert data["role"] == "admin"
    assert data["authorized"] is True


def test_default_user_role_preserved_and_rejected_with_403(
    client: TestClient, db: Session
) -> None:
    user, headers = _create_user_with_role(
        client, db, "candidate_default@nextround.in", role="user"
    )
    assert user.role == "user"

    # Candidate endpoint still works
    me_res = client.get("/api/v1/users/me", headers=headers)
    assert me_res.status_code == status.HTTP_200_OK
    assert me_res.json()["role"] == "user"

    # Reviewer endpoint rejects default candidate role
    review_res = client.get("/api/v1/reviews/me", headers=headers)
    assert review_res.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.parametrize("role", ["candidate", "moderator", "REVIEWER", "staff"])
def test_other_roles_rejected_with_403(
    client: TestClient, db: Session, role: str
) -> None:
    _, headers = _create_user_with_role(
        client, db, f"{role.lower()}_user@nextround.in", role=role
    )
    response = client.get("/api/v1/reviews/me", headers=headers)
    assert response.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.parametrize("role", ["reviewer", "admin"])
def test_inactive_reviewer_or_admin_rejected_with_401(
    client: TestClient, db: Session, role: str
) -> None:
    _, headers = _create_user_with_role(
        client, db, f"inactive_{role}@nextround.in", role=role, is_active=False
    )
    response = client.get("/api/v1/reviews/me", headers=headers)
    assert response.status_code == status.HTTP_401_UNAUTHORIZED


def test_reviews_unauthenticated_and_invalid_tokens_rejected_with_401(
    client: TestClient,
) -> None:
    # Missing Authorization header
    no_auth = client.get("/api/v1/reviews/me")
    assert no_auth.status_code == status.HTTP_401_UNAUTHORIZED

    # Invalid JWT
    bad_auth = client.get(
        "/api/v1/reviews/me", headers={"Authorization": "Bearer invalid-token"}
    )
    assert bad_auth.status_code == status.HTTP_401_UNAUTHORIZED

    # Expired JWT
    expired = create_access_token(
        subject=uuid.uuid4(), expires_delta=timedelta(minutes=-5)
    )
    exp_auth = client.get(
        "/api/v1/reviews/me", headers={"Authorization": f"Bearer {expired}"}
    )
    assert exp_auth.status_code == status.HTTP_401_UNAUTHORIZED

    # Nonexistent user
    missing = create_access_token(subject=uuid.uuid4())
    missing_auth = client.get(
        "/api/v1/reviews/me", headers={"Authorization": f"Bearer {missing}"}
    )
    assert missing_auth.status_code == status.HTTP_401_UNAUTHORIZED


# ==============================================================================
# Schema Validation & Boundary Tests
# ==============================================================================


def test_criterion_review_input_validation() -> None:
    # Optional reviewer_comments defaults to empty string without non-empty restriction
    minimal = CriterionReviewInput(
        criterion_id="  crit-1  ",
        determination=CriterionDetermination.MET,
    )
    assert minimal.criterion_id == "crit-1"
    assert minimal.reviewer_comments == ""

    empty_comment = CriterionReviewInput(
        criterion_id="crit-2",
        determination=CriterionDetermination.PARTIALLY_MET,
        reviewer_comments="",
    )
    assert empty_comment.reviewer_comments == ""

    # Blank criterion_id is rejected
    with pytest.raises(ValidationError):
        CriterionReviewInput(
            criterion_id="   ",
            determination=CriterionDetermination.NOT_MET,
        )

    # Extra fields forbidden
    with pytest.raises(ValidationError):
        CriterionReviewInput(
            criterion_id="crit-1",
            determination=CriterionDetermination.MET,
            rubric_metadata={"secret": True},  # type: ignore[call-arg]
        )


def test_manual_review_draft_create_validation() -> None:
    draft = ManualReviewDraftCreate(
        candidate_feedback="Clear reasoning.",
        internal_notes="Double-check edge case.",
        criterion_reviews=[
            CriterionReviewInput(
                criterion_id="c1",
                determination=CriterionDetermination.MET,
                reviewer_comments="Good",
            )
        ],
    )
    assert len(draft.criterion_reviews) == 1

    # Reject duplicate criterion_id
    with pytest.raises(ValidationError, match="Duplicate criterion_id"):
        ManualReviewDraftCreate(
            criterion_reviews=[
                CriterionReviewInput(
                    criterion_id="c1", determination=CriterionDetermination.MET
                ),
                CriterionReviewInput(
                    criterion_id="c1", determination=CriterionDetermination.NOT_MET
                ),
            ]
        )

    # Reject unknown fields
    with pytest.raises(ValidationError):
        ManualReviewDraftCreate(
            worker_id="worker-1",  # type: ignore[call-arg]
        )


def test_manual_review_draft_update_patch_semantics() -> None:
    # Empty PATCH payload rejected
    with pytest.raises(ValidationError, match="Update payload cannot be empty"):
        ManualReviewDraftUpdate()

    # Partial update: candidate_feedback only
    patch_feedback = ManualReviewDraftUpdate(candidate_feedback="Updated feedback")
    assert patch_feedback.model_fields_set == {"candidate_feedback"}
    assert patch_feedback.candidate_feedback == "Updated feedback"

    # Explicit null allowed for clearing candidate_feedback and internal_notes
    clear_notes = ManualReviewDraftUpdate(
        candidate_feedback=None,
        internal_notes=None,
    )
    assert clear_notes.model_fields_set == {"candidate_feedback", "internal_notes"}
    assert clear_notes.candidate_feedback is None
    assert clear_notes.internal_notes is None

    # Explicit null rejected for criterion_reviews
    with pytest.raises(ValidationError, match="criterion_reviews cannot be null"):
        ManualReviewDraftUpdate(criterion_reviews=None)

    # Empty list allowed for criterion_reviews (replaces complete draft criterion set)
    clear_criteria = ManualReviewDraftUpdate(criterion_reviews=[])
    assert clear_criteria.criterion_reviews == []

    # Duplicate criterion_id rejected on PATCH
    with pytest.raises(ValidationError, match="Duplicate criterion_id"):
        ManualReviewDraftUpdate(
            criterion_reviews=[
                CriterionReviewInput(
                    criterion_id="c1", determination=CriterionDetermination.MET
                ),
                CriterionReviewInput(
                    criterion_id="c1", determination=CriterionDetermination.NOT_MET
                ),
            ]
        )

    # Unknown fields rejected
    with pytest.raises(ValidationError):
        ManualReviewDraftUpdate(
            status="SUBMITTED",  # type: ignore[call-arg]
        )


def test_review_queue_filters_bounds_and_extra_forbid() -> None:
    filters = ReviewQueueFilters(
        assignment_status=ReviewAssignmentStatus.UNASSIGNED,
        mine_only=True,
        limit=50,
        offset=10,
    )
    assert filters.limit == 50
    assert filters.offset == 10
    assert filters.mine_only is True

    with pytest.raises(ValidationError):
        ReviewQueueFilters(limit=0)
    with pytest.raises(ValidationError):
        ReviewQueueFilters(limit=101)
    with pytest.raises(ValidationError):
        ReviewQueueFilters(offset=-1)
    with pytest.raises(ValidationError):
        ReviewQueueFilters(lease_token=uuid.uuid4())  # type: ignore[call-arg]


def test_review_response_schemas_utc_normalization_and_extra_forbid() -> None:
    naive_dt = datetime(2026, 12, 10, 10, 30, 0)
    offset_dt = datetime(
        2026, 12, 10, 16, 0, 0, tzinfo=timezone(timedelta(hours=5, minutes=30))
    )

    criterion_review = ReviewCriterionReviewResponse(
        criterion_id="c1",
        determination=CriterionDetermination.MET,
        reviewer_comments="",
        created_at=naive_dt,
        updated_at=offset_dt,
    )
    assert criterion_review.created_at.tzinfo == UTC
    assert criterion_review.updated_at.tzinfo == UTC
    assert criterion_review.updated_at.hour == 10

    manual_review = ManualReviewResponse(
        id=uuid.uuid4(),
        task_evaluation_id=uuid.uuid4(),
        reviewer_id=uuid.uuid4(),
        revision=1,
        status=ManualReviewStatus.DRAFT,
        candidate_feedback=None,
        internal_notes="Private note",
        criterion_reviews=[criterion_review],
        submitted_at=None,
        created_at=naive_dt,
        updated_at=naive_dt,
    )
    assert manual_review.created_at.tzinfo == UTC

    queue_item = ReviewQueueItemResponse(
        task_evaluation_id=uuid.uuid4(),
        evaluation_run_id=uuid.uuid4(),
        attempt_id=uuid.uuid4(),
        assessment_definition_id=uuid.uuid4(),
        assessment_title="System Design",
        task_id=uuid.uuid4(),
        task_identifier="task-1",
        task_title="Design Queue",
        task_type=TaskType.FREE_RESPONSE,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
        assignment_status=ReviewAssignmentStatus.UNASSIGNED,
        is_assigned_to_me=False,
        has_my_draft=False,
        created_at=naive_dt,
        updated_at=naive_dt,
    )
    queue_page = ReviewQueueResponse(items=[queue_item], total=1, limit=20, offset=0)
    assert queue_page.items[0].created_at.tzinfo == UTC

    workspace = ReviewTaskWorkspaceResponse(
        task_evaluation_id=queue_item.task_evaluation_id,
        evaluation_run_id=queue_item.evaluation_run_id,
        attempt_id=queue_item.attempt_id,
        assessment_definition_id=queue_item.assessment_definition_id,
        assessment_title="System Design",
        task_id=queue_item.task_id,
        task_identifier="task-1",
        task_title="Design Queue",
        task_prompt="Design a distributed queue.",
        task_type=TaskType.FREE_RESPONSE,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
        assignment_status=ReviewAssignmentStatus.IN_REVIEW,
        is_assigned_to_me=True,
        is_manual_complete=False,
        task_payload={"prompt": "Design a distributed queue."},
        submission_payload={"response_text": "Use partitioned logs."},
        rubric_criteria=[
            ReviewCriterionDefinitionResponse(
                criterion_id="c1",
                name="Scalability",
                description="Addresses partitioning and backpressure.",
            )
        ],
        active_draft=manual_review,
        created_at=naive_dt,
        updated_at=naive_dt,
    )
    assert workspace.created_at.tzinfo == UTC

    claim = ReviewClaimResponse(
        task_evaluation_id=queue_item.task_evaluation_id,
        assignment_status=ReviewAssignmentStatus.IN_REVIEW,
        assigned_reviewer_id=manual_review.reviewer_id,
        claimed_at=naive_dt,
    )
    assert claim.claimed_at.tzinfo == UTC

    submit = ManualReviewSubmitResponse(
        review=manual_review,
        task_evaluation_id=queue_item.task_evaluation_id,
        assignment_status=ReviewAssignmentStatus.FINALIZED,
        is_manual_complete=True,
        evaluation_run_status=EvaluationRunStatus.COMPLETED,
        submitted_at=naive_dt,
    )
    assert submit.submitted_at.tzinfo == UTC

    access = ReviewerAccessResponse(
        reviewer_id=manual_review.reviewer_id,
        role="reviewer",
    )
    assert access.authorized is True

    # Sensitive internal fields are forbidden on reviewer schemas
    with pytest.raises(ValidationError):
        ReviewTaskWorkspaceResponse(
            **workspace.model_dump(),
            rubric_metadata_snapshot={"answer_key": "secret"},  # type: ignore[call-arg]
        )


def test_candidate_facing_schemas_exclude_reviewer_internals() -> None:
    assert "internal_notes" not in TaskEvaluationResultResponse.model_fields
    assert "assigned_reviewer_id" not in TaskEvaluationResultResponse.model_fields
    assert "rubric_metadata" not in TaskEvaluationResultResponse.model_fields
    assert "internal_notes" not in CriterionResultResponse.model_fields
