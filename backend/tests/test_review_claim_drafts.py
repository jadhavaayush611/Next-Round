import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.security import create_access_token
from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.assessment_definition import (
    AssessmentDefinition,
    AssessmentDifficulty,
    AssessmentStatus,
    AssessmentType,
)
from app.models.assessment_task import AssessmentTask, TaskType
from app.models.evaluation import (
    EvaluationRun,
    EvaluationRunStatus,
    ManualReview,
    ManualReviewStatus,
    ParticipationStatus,
    ReviewAssignmentStatus,
    TaskEvaluation,
)
from app.models.evaluation_rubric import EvaluationMode, EvaluationRubric
from app.models.user import User


def _create_user(
    db: Session, *, email: str, role: str = "user", is_active: bool = True
) -> tuple[User, dict[str, str]]:
    user = User(
        email=email,
        name=f"Name {email}",
        hashed_password="hashed_password",
        role=role,
        is_active=is_active,
    )
    db.add(user)
    db.flush()
    token = create_access_token(subject=user.id)
    return user, {"Authorization": f"Bearer {token}"}


def _create_task_eval(
    db: Session,
    *,
    candidate: User,
    evaluation_mode: EvaluationMode = EvaluationMode.RUBRIC_MANUAL,
    run_status: EvaluationRunStatus = EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
    attempt_status: AttemptStatus = AttemptStatus.MANUAL_REVIEW_PENDING,
    run_number: int = 1,
    is_manual_complete: bool = False,
    assignment_status: ReviewAssignmentStatus = ReviewAssignmentStatus.UNASSIGNED,
    assigned_reviewer_id: uuid.UUID | None = None,
    criteria: list[dict[str, Any]] | None = None,
    rubric_metadata: dict[str, Any] | None = None,
    attempt: AssessmentAttempt | None = None,
) -> tuple[AssessmentAttempt, EvaluationRun, TaskEvaluation]:
    uid = uuid.uuid4().hex[:6]
    if attempt is None:
        definition = AssessmentDefinition(
            identifier=f"claim-def-{uid}",
            version=1,
            title=f"Claim Assessment {uid}",
            description="Assessment for claim and draft tests.",
            assessment_type=AssessmentType.PRACTICAL_CODING,
            difficulty=AssessmentDifficulty.INTERMEDIATE,
            duration_minutes=45,
            status=AssessmentStatus.PUBLISHED,
        )
        db.add(definition)
        db.flush()

        task = AssessmentTask(
            assessment_definition_id=definition.id,
            identifier=f"task-{uid}",
            order_index=0,
            task_type=TaskType.FREE_RESPONSE,
            title=f"Task {uid}",
            prompt=f"Prompt {uid}",
            payload={},
            task_metadata={},
        )
        db.add(task)
        db.flush()

        rubric_criteria = criteria or [
            {
                "criterion_id": "crit-1",
                "name": "Clarity",
                "description": "Clear reasoning.",
            },
            {
                "criterion_id": "crit-2",
                "name": "Correctness",
                "description": "Technically accurate.",
            },
        ]
        rubric = EvaluationRubric(
            task_id=task.id,
            evaluation_mode=evaluation_mode,
            criteria=rubric_criteria,
            rubric_metadata=rubric_metadata or {},
        )
        db.add(rubric)
        db.flush()

        attempt = AssessmentAttempt(
            user_id=candidate.id,
            assessment_definition_id=definition.id,
            status=attempt_status,
            attempt_number=1,
            started_at=datetime.now(UTC) - timedelta(minutes=10),
            submitted_at=datetime.now(UTC) - timedelta(minutes=5),
        )
        db.add(attempt)
        db.flush()
    else:
        definition_id = attempt.assessment_definition_id
        found_task = (
            db.query(AssessmentTask)
            .filter(AssessmentTask.assessment_definition_id == definition_id)
            .first()
        )
        assert found_task is not None
        task = found_task
        rubric_criteria = criteria or [
            {"criterion_id": "crit-1", "name": "Clarity", "description": "Clear."}
        ]

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=attempt.assessment_definition_id,
        run_number=run_number,
        status=run_status,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash=f"r-{run_number}-{uid}",
        submission_snapshot_hash=f"s-{run_number}-{uid}",
    )
    db.add(run)
    db.flush()

    te = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task.id,
        assessment_definition_id=attempt.assessment_definition_id,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=evaluation_mode,
        is_automated_complete=True,
        is_manual_complete=is_manual_complete,
        task_payload_snapshot={},
        rubric_criteria_snapshot=rubric_criteria,
        rubric_metadata_snapshot=rubric_metadata or {},
        submission_payload_snapshot={
            "response_text": "My answer",
            "format": "markdown",
        },
        evaluator_version="v1.0.0",
        schema_version=1,
        assigned_reviewer_id=assigned_reviewer_id,
        assignment_status=assignment_status,
    )
    db.add(te)
    db.flush()
    return attempt, run, te


# ==============================================================================
# Claiming Tests
# ==============================================================================


def test_claim_task_lifecycle_idempotency_conflict_and_auth(
    client: TestClient, db: Session
) -> None:
    rev1, rev1_headers = _create_user(db, email="crev1@nextround.in", role="reviewer")
    _, rev2_headers = _create_user(db, email="crev2@nextround.in", role="reviewer")
    _, cand_headers = _create_user(db, email="ccand@nextround.in", role="user")
    _, inactive_headers = _create_user(
        db, email="cinactive@nextround.in", role="reviewer", is_active=False
    )
    candidate, _ = _create_user(db, email="cowner@nextround.in", role="user")

    _, _, te = _create_task_eval(db, candidate=candidate)
    db.commit()

    # Unauthorized & role checks
    assert (
        client.post(f"/api/v1/reviews/tasks/{te.id}/claim").status_code
        == status.HTTP_401_UNAUTHORIZED
    )
    assert (
        client.post(
            f"/api/v1/reviews/tasks/{te.id}/claim", headers=inactive_headers
        ).status_code
        == status.HTTP_401_UNAUTHORIZED
    )
    assert (
        client.post(
            f"/api/v1/reviews/tasks/{te.id}/claim", headers=cand_headers
        ).status_code
        == status.HTTP_403_FORBIDDEN
    )

    # 1. Reviewer 1 claims unassigned task
    res1 = client.post(f"/api/v1/reviews/tasks/{te.id}/claim", headers=rev1_headers)
    assert res1.status_code == status.HTTP_200_OK
    body1 = res1.json()
    assert body1["task_evaluation_id"] == str(te.id)
    assert body1["assignment_status"] == "IN_REVIEW"
    assert body1["assigned_reviewer_id"] == str(rev1.id)

    # 2. Same reviewer re-claiming is idempotent
    res2 = client.post(f"/api/v1/reviews/tasks/{te.id}/claim", headers=rev1_headers)
    assert res2.status_code == status.HTTP_200_OK
    assert res2.json()["assigned_reviewer_id"] == str(rev1.id)

    # 3. Competing reviewer gets 409 Conflict
    res_conflict = client.post(
        f"/api/v1/reviews/tasks/{te.id}/claim", headers=rev2_headers
    )
    assert res_conflict.status_code == status.HTTP_409_CONFLICT
    assert str(candidate.id) not in res_conflict.text


def test_claim_rejects_self_review_and_ineligible_tasks(
    client: TestClient, db: Session
) -> None:
    self_reviewer, self_headers = _create_user(
        db, email="selfrev@nextround.in", role="reviewer"
    )
    _, other_headers = _create_user(db, email="otherrev@nextround.in", role="reviewer")
    candidate, _ = _create_user(db, email="cand_elig@nextround.in", role="user")

    # 1. Self-review attempt -> 409 without exposing candidate identity
    _, _, te_self = _create_task_eval(db, candidate=self_reviewer)

    # 2. Completed task -> 404
    _, _, te_completed = _create_task_eval(
        db,
        candidate=candidate,
        run_status=EvaluationRunStatus.COMPLETED,
        attempt_status=AttemptStatus.EVALUATED,
        evaluation_mode=EvaluationMode.AUTOMATED,
        is_manual_complete=True,
    )

    # 3. Superseded run -> 404
    attempt_sup, _, te_sup_old = _create_task_eval(
        db, candidate=candidate, run_number=1
    )
    _create_task_eval(
        db,
        candidate=candidate,
        attempt=attempt_sup,
        run_number=2,
        run_status=EvaluationRunStatus.COMPLETED,
        attempt_status=AttemptStatus.EVALUATED,
        evaluation_mode=EvaluationMode.AUTOMATED,
        is_manual_complete=True,
    )
    db.commit()

    self_res = client.post(
        f"/api/v1/reviews/tasks/{te_self.id}/claim", headers=self_headers
    )
    assert self_res.status_code == status.HTTP_409_CONFLICT
    assert "selfrev@nextround.in" not in self_res.text

    assert (
        client.post(
            f"/api/v1/reviews/tasks/{te_completed.id}/claim", headers=other_headers
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert (
        client.post(
            f"/api/v1/reviews/tasks/{te_sup_old.id}/claim", headers=other_headers
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert (
        client.post(
            f"/api/v1/reviews/tasks/{uuid.uuid4()}/claim", headers=other_headers
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )


# ==============================================================================
# Draft Creation Tests
# ==============================================================================


def test_create_draft_requires_claim_enforces_uniqueness_and_validates_criteria(
    client: TestClient, db: Session
) -> None:
    rev1, rev1_headers = _create_user(db, email="drev1@nextround.in", role="reviewer")
    _, rev2_headers = _create_user(db, email="drev2@nextround.in", role="reviewer")
    candidate, cand_headers = _create_user(db, email="dcand@nextround.in", role="user")

    _, _, te = _create_task_eval(
        db,
        candidate=candidate,
        evaluation_mode=EvaluationMode.RUBRIC_SEMI_AUTOMATED,
        criteria=[
            {
                "criterion_id": "crit-auto",
                "name": "Auto",
                "description": "Automated check.",
                "is_automated": True,
            },
            {
                "criterion_id": "crit-manual-1",
                "name": "Manual 1",
                "description": "Human check 1.",
            },
            {
                "criterion_id": "crit-manual-2",
                "name": "Manual 2",
                "description": "Human check 2.",
            },
        ],
    )
    db.commit()

    # 1. Unassigned task cannot have a draft created -> 409 (no auto-claim)
    unclaimed_res = client.post(
        f"/api/v1/reviews/tasks/{te.id}/drafts",
        headers=rev1_headers,
        json={"candidate_feedback": "Premature"},
    )
    assert unclaimed_res.status_code == status.HTTP_409_CONFLICT
    db.expire_all()
    te_refreshed = db.get(TaskEvaluation, te.id)
    assert te_refreshed is not None
    assert te_refreshed.assignment_status == ReviewAssignmentStatus.UNASSIGNED

    # Claim as reviewer 1
    assert (
        client.post(
            f"/api/v1/reviews/tasks/{te.id}/claim", headers=rev1_headers
        ).status_code
        == status.HTTP_200_OK
    )

    # 2. Differently claimed task -> 409 for reviewer 2
    assert (
        client.post(
            f"/api/v1/reviews/tasks/{te.id}/drafts",
            headers=rev2_headers,
            json={"candidate_feedback": "Wrong reviewer"},
        ).status_code
        == status.HTTP_409_CONFLICT
    )

    # 3. Spoofing protected fields rejected with 422
    assert (
        client.post(
            f"/api/v1/reviews/tasks/{te.id}/drafts",
            headers=rev1_headers,
            json={"status": "SUBMITTED"},
        ).status_code
        == status.HTTP_422_UNPROCESSABLE_CONTENT
    )

    # 4. Automated criterion in semi-automated task rejected with 422
    auto_res = client.post(
        f"/api/v1/reviews/tasks/{te.id}/drafts",
        headers=rev1_headers,
        json={
            "criterion_reviews": [
                {
                    "criterion_id": "crit-auto",
                    "determination": "MET",
                    "reviewer_comments": "Trying to override auto",
                }
            ]
        },
    )
    assert auto_res.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    # 5. Unknown criterion_id rejected with 422
    bad_cid = client.post(
        f"/api/v1/reviews/tasks/{te.id}/drafts",
        headers=rev1_headers,
        json={
            "criterion_reviews": [
                {
                    "criterion_id": "nonexistent-crit",
                    "determination": "MET",
                }
            ]
        },
    )
    assert bad_cid.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    # 6. Duplicate criterion_id rejected with 422
    dup_cid = client.post(
        f"/api/v1/reviews/tasks/{te.id}/drafts",
        headers=rev1_headers,
        json={
            "criterion_reviews": [
                {"criterion_id": "crit-manual-1", "determination": "MET"},
                {"criterion_id": "crit-manual-1", "determination": "NOT_MET"},
            ]
        },
    )
    assert dup_cid.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    # 7. Valid draft creation -> 201 Created
    create_res = client.post(
        f"/api/v1/reviews/tasks/{te.id}/drafts",
        headers=rev1_headers,
        json={
            "candidate_feedback": "Good start.",
            "internal_notes": "PRIVATE_DRAFT_NOTE_XYZ",
            "criterion_reviews": [
                {
                    "criterion_id": "crit-manual-1",
                    "determination": "MET",
                    "reviewer_comments": "Solid reasoning.",
                }
            ],
        },
    )
    assert create_res.status_code == status.HTTP_201_CREATED
    draft = create_res.json()
    assert draft["reviewer_id"] == str(rev1.id)
    assert draft["revision"] == 1
    assert draft["status"] == "DRAFT"
    assert draft["internal_notes"] == "PRIVATE_DRAFT_NOTE_XYZ"
    assert len(draft["criterion_reviews"]) == 1

    # 8. Duplicate active draft returns 409 (not idempotent)
    dup_draft_res = client.post(
        f"/api/v1/reviews/tasks/{te.id}/drafts",
        headers=rev1_headers,
        json={"candidate_feedback": "Second draft"},
    )
    assert dup_draft_res.status_code == status.HTTP_409_CONFLICT

    # 9. Candidate-facing results do not expose draft or internal_notes
    cand_res = client.get(
        f"/api/v1/assessments/attempts/{te.attempt_id}/results/tasks",
        headers=cand_headers,
    )
    assert cand_res.status_code == status.HTTP_200_OK
    assert "PRIVATE_DRAFT_NOTE_XYZ" not in cand_res.text
    assert "Good start." not in cand_res.text


def test_create_draft_allows_empty_criterion_list_and_allocates_revision_after_submitted(
    client: TestClient, db: Session
) -> None:
    rev1, rev1_headers = _create_user(
        db, email="drev_rev@nextround.in", role="reviewer"
    )
    candidate, _ = _create_user(db, email="dcand_rev@nextround.in", role="user")
    _, _, te = _create_task_eval(
        db,
        candidate=candidate,
        assignment_status=ReviewAssignmentStatus.IN_REVIEW,
        assigned_reviewer_id=rev1.id,
    )
    db.add(
        ManualReview(
            task_evaluation_id=te.id,
            reviewer_id=rev1.id,
            revision=1,
            status=ManualReviewStatus.SUBMITTED,
            submitted_at=datetime.now(UTC),
        )
    )
    db.commit()

    res = client.post(
        f"/api/v1/reviews/tasks/{te.id}/drafts",
        headers=rev1_headers,
        json={"criterion_reviews": []},
    )
    assert res.status_code == status.HTTP_201_CREATED
    body = res.json()
    assert body["revision"] == 2
    assert body["criterion_reviews"] == []


# ==============================================================================
# Draft Editing (PATCH) Tests
# ==============================================================================


def test_patch_draft_semantics_ownership_immutability_and_atomic_rollback(
    client: TestClient, db: Session
) -> None:
    rev1, rev1_headers = _create_user(db, email="prev1@nextround.in", role="reviewer")
    _, rev2_headers = _create_user(db, email="prev2@nextround.in", role="reviewer")
    candidate, _ = _create_user(db, email="pcand@nextround.in", role="user")

    _, _, te = _create_task_eval(
        db,
        candidate=candidate,
        evaluation_mode=EvaluationMode.RUBRIC_SEMI_AUTOMATED,
        assignment_status=ReviewAssignmentStatus.IN_REVIEW,
        assigned_reviewer_id=rev1.id,
        criteria=[
            {
                "criterion_id": "crit-auto",
                "name": "Auto",
                "description": "Auto.",
                "is_automated": True,
            },
            {"criterion_id": "crit-1", "name": "C1", "description": "D1"},
            {"criterion_id": "crit-2", "name": "C2", "description": "D2"},
        ],
    )
    db.commit()

    # Create initial draft with crit-1
    create_res = client.post(
        f"/api/v1/reviews/tasks/{te.id}/drafts",
        headers=rev1_headers,
        json={
            "candidate_feedback": "Initial feedback",
            "internal_notes": "Initial internal note",
            "criterion_reviews": [
                {
                    "criterion_id": "crit-1",
                    "determination": "MET",
                    "reviewer_comments": "Good",
                }
            ],
        },
    )
    assert create_res.status_code == status.HTTP_201_CREATED
    draft_id = create_res.json()["id"]

    # 1. Another reviewer cannot PATCH it -> 404
    assert (
        client.patch(
            f"/api/v1/reviews/drafts/{draft_id}",
            headers=rev2_headers,
            json={"candidate_feedback": "Hijack"},
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )

    # 2. Partial update: only candidate_feedback changes; internal_notes and criterion_reviews remain
    patch1 = client.patch(
        f"/api/v1/reviews/drafts/{draft_id}",
        headers=rev1_headers,
        json={"candidate_feedback": "Updated feedback"},
    )
    assert patch1.status_code == status.HTTP_200_OK
    b1 = patch1.json()
    assert b1["candidate_feedback"] == "Updated feedback"
    assert b1["internal_notes"] == "Initial internal note"
    assert [c["criterion_id"] for c in b1["criterion_reviews"]] == ["crit-1"]

    # 3. Explicit null clears nullable text fields
    patch_clear = client.patch(
        f"/api/v1/reviews/drafts/{draft_id}",
        headers=rev1_headers,
        json={"candidate_feedback": None, "internal_notes": None},
    )
    assert patch_clear.status_code == status.HTTP_200_OK
    assert patch_clear.json()["candidate_feedback"] is None
    assert patch_clear.json()["internal_notes"] is None

    # 4. Criterion replacement removes omitted prior criteria
    patch_replace = client.patch(
        f"/api/v1/reviews/drafts/{draft_id}",
        headers=rev1_headers,
        json={
            "criterion_reviews": [
                {
                    "criterion_id": "crit-2",
                    "determination": "PARTIALLY_MET",
                    "reviewer_comments": "Replaced crit-1 with crit-2",
                }
            ]
        },
    )
    assert patch_replace.status_code == status.HTTP_200_OK
    assert [c["criterion_id"] for c in patch_replace.json()["criterion_reviews"]] == [
        "crit-2"
    ]

    # 5. Invalid criterion replacement (including automated criterion) leaves draft unmutated
    bad_patch = client.patch(
        f"/api/v1/reviews/drafts/{draft_id}",
        headers=rev1_headers,
        json={
            "candidate_feedback": "Should not persist",
            "criterion_reviews": [
                {"criterion_id": "crit-auto", "determination": "MET"},
            ],
        },
    )
    assert bad_patch.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    ws = client.get(f"/api/v1/reviews/tasks/{te.id}", headers=rev1_headers).json()
    assert ws["active_draft"]["candidate_feedback"] is None
    assert [c["criterion_id"] for c in ws["active_draft"]["criterion_reviews"]] == [
        "crit-2"
    ]

    # 6. Submitted review cannot be modified -> 409
    submitted_rev = ManualReview(
        task_evaluation_id=te.id,
        reviewer_id=rev1.id,
        revision=2,
        status=ManualReviewStatus.SUBMITTED,
        submitted_at=datetime.now(UTC),
    )
    db.add(submitted_rev)
    db.commit()

    sub_patch = client.patch(
        f"/api/v1/reviews/drafts/{submitted_rev.id}",
        headers=rev1_headers,
        json={"candidate_feedback": "Mutate submitted"},
    )
    assert sub_patch.status_code == status.HTTP_409_CONFLICT


def test_patch_draft_rejected_when_parent_task_finalized(
    client: TestClient, db: Session
) -> None:
    rev1, rev1_headers = _create_user(
        db, email="prev_fin@nextround.in", role="reviewer"
    )
    candidate, _ = _create_user(db, email="pcand_fin@nextround.in", role="user")
    _, _, te = _create_task_eval(
        db,
        candidate=candidate,
        assignment_status=ReviewAssignmentStatus.IN_REVIEW,
        assigned_reviewer_id=rev1.id,
    )
    db.commit()

    create_res = client.post(
        f"/api/v1/reviews/tasks/{te.id}/drafts",
        headers=rev1_headers,
        json={
            "candidate_feedback": "Original feedback",
            "internal_notes": "Original notes",
            "criterion_reviews": [
                {
                    "criterion_id": "crit-1",
                    "determination": "MET",
                    "reviewer_comments": "Initial comment",
                }
            ],
        },
    )
    assert create_res.status_code == status.HTTP_201_CREATED
    draft_id = uuid.UUID(create_res.json()["id"])

    # Mark parent task manually finalized
    te_db = db.get(TaskEvaluation, te.id)
    assert te_db is not None
    te_db.is_manual_complete = True
    te_db.assignment_status = ReviewAssignmentStatus.FINALIZED
    db.commit()

    patch_res = client.patch(
        f"/api/v1/reviews/drafts/{draft_id}",
        headers=rev1_headers,
        json={
            "candidate_feedback": "Should fail",
            "criterion_reviews": [
                {"criterion_id": "crit-2", "determination": "NOT_MET"}
            ],
        },
    )
    assert patch_res.status_code == status.HTTP_409_CONFLICT

    db.expire_all()
    persisted = db.get(ManualReview, draft_id)
    assert persisted is not None
    assert persisted.status == ManualReviewStatus.DRAFT
    assert persisted.candidate_feedback == "Original feedback"
    assert persisted.internal_notes == "Original notes"
    assert [cr.criterion_id for cr in persisted.criterion_reviews] == ["crit-1"]


def test_patch_draft_rejected_when_run_superseded(
    client: TestClient, db: Session
) -> None:
    rev1, rev1_headers = _create_user(
        db, email="prev_sup@nextround.in", role="reviewer"
    )
    candidate, _ = _create_user(db, email="pcand_sup@nextround.in", role="user")
    attempt, _, te = _create_task_eval(
        db,
        candidate=candidate,
        run_number=1,
        assignment_status=ReviewAssignmentStatus.IN_REVIEW,
        assigned_reviewer_id=rev1.id,
    )
    db.commit()

    create_res = client.post(
        f"/api/v1/reviews/tasks/{te.id}/drafts",
        headers=rev1_headers,
        json={
            "candidate_feedback": "Run 1 feedback",
            "criterion_reviews": [{"criterion_id": "crit-1", "determination": "MET"}],
        },
    )
    assert create_res.status_code == status.HTTP_201_CREATED
    draft_id = uuid.UUID(create_res.json()["id"])

    # Supersede run 1 with run 2
    _create_task_eval(
        db,
        candidate=candidate,
        attempt=attempt,
        run_number=2,
        run_status=EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
    )
    db.commit()

    patch_res = client.patch(
        f"/api/v1/reviews/drafts/{draft_id}",
        headers=rev1_headers,
        json={"candidate_feedback": "Should fail on superseded run"},
    )
    assert patch_res.status_code == status.HTTP_409_CONFLICT

    db.expire_all()
    persisted = db.get(ManualReview, draft_id)
    assert persisted is not None
    assert persisted.status == ManualReviewStatus.DRAFT
    assert persisted.candidate_feedback == "Run 1 feedback"
    assert [cr.criterion_id for cr in persisted.criterion_reviews] == ["crit-1"]


def test_patch_draft_with_empty_criterion_list_clears_criteria(
    client: TestClient, db: Session
) -> None:
    rev1, rev1_headers = _create_user(
        db, email="prev_empty@nextround.in", role="reviewer"
    )
    candidate, _ = _create_user(db, email="pcand_empty@nextround.in", role="user")
    _, _, te = _create_task_eval(
        db,
        candidate=candidate,
        assignment_status=ReviewAssignmentStatus.IN_REVIEW,
        assigned_reviewer_id=rev1.id,
    )
    db.commit()

    create_res = client.post(
        f"/api/v1/reviews/tasks/{te.id}/drafts",
        headers=rev1_headers,
        json={
            "candidate_feedback": "Keep feedback",
            "internal_notes": "Keep notes",
            "criterion_reviews": [{"criterion_id": "crit-1", "determination": "MET"}],
        },
    )
    assert create_res.status_code == status.HTTP_201_CREATED
    draft_id = uuid.UUID(create_res.json()["id"])

    patch_res = client.patch(
        f"/api/v1/reviews/drafts/{draft_id}",
        headers=rev1_headers,
        json={"criterion_reviews": []},
    )
    assert patch_res.status_code == status.HTTP_200_OK
    body = patch_res.json()
    assert body["criterion_reviews"] == []
    assert body["candidate_feedback"] == "Keep feedback"
    assert body["internal_notes"] == "Keep notes"
    assert body["status"] == "DRAFT"

    db.expire_all()
    persisted = db.get(ManualReview, draft_id)
    assert persisted is not None
    assert persisted.status == ManualReviewStatus.DRAFT
    assert persisted.candidate_feedback == "Keep feedback"
    assert persisted.internal_notes == "Keep notes"
    assert persisted.criterion_reviews == []
