import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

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
    CriterionDetermination,
    CriterionEvaluation,
    EvaluationRun,
    EvaluationRunStatus,
    ManualCriterionReview,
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


def _create_run_with_tasks(
    db: Session,
    *,
    candidate: User,
    tasks_spec: list[dict[str, Any]],
    run_status: EvaluationRunStatus = EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
    attempt_status: AttemptStatus = AttemptStatus.MANUAL_REVIEW_PENDING,
    run_number: int = 1,
    attempt: AssessmentAttempt | None = None,
) -> tuple[AssessmentAttempt, EvaluationRun, list[TaskEvaluation]]:
    uid = uuid.uuid4().hex[:6]
    if attempt is None:
        definition = AssessmentDefinition(
            identifier=f"sub-def-{uid}",
            version=1,
            title=f"Submission Assessment {uid}",
            description="Assessment for submission tests.",
            assessment_type=AssessmentType.PRACTICAL_CODING,
            difficulty=AssessmentDifficulty.INTERMEDIATE,
            duration_minutes=45,
            status=AssessmentStatus.PUBLISHED,
        )
        db.add(definition)
        db.flush()

        tasks: list[AssessmentTask] = []
        for idx, spec in enumerate(tasks_spec):
            t = AssessmentTask(
                assessment_definition_id=definition.id,
                identifier=spec["identifier"],
                order_index=idx,
                task_type=spec.get("task_type", TaskType.FREE_RESPONSE),
                title=spec.get("title", f"Task {idx}"),
                prompt=spec.get("prompt", f"Prompt {idx}"),
                payload=spec.get("payload", {}),
                task_metadata={},
            )
            db.add(t)
            db.flush()
            db.add(
                EvaluationRubric(
                    task_id=t.id,
                    evaluation_mode=spec["evaluation_mode"],
                    criteria=spec["criteria"],
                    rubric_metadata=spec.get("rubric_metadata", {}),
                )
            )
            db.flush()
            tasks.append(t)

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
        tasks = (
            db.query(AssessmentTask)
            .filter(
                AssessmentTask.assessment_definition_id
                == attempt.assessment_definition_id
            )
            .order_by(AssessmentTask.order_index.asc())
            .all()
        )

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=attempt.assessment_definition_id,
        run_number=run_number,
        status=run_status,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash=f"rh-{run_number}-{uid}",
        submission_snapshot_hash=f"sh-{run_number}-{uid}",
    )
    db.add(run)
    db.flush()

    task_evals: list[TaskEvaluation] = []
    for t, spec in zip(tasks, tasks_spec, strict=True):
        te = TaskEvaluation(
            evaluation_run_id=run.id,
            attempt_id=attempt.id,
            task_id=t.id,
            assessment_definition_id=attempt.assessment_definition_id,
            participation_status=ParticipationStatus.ATTEMPTED,
            evaluation_mode=spec["evaluation_mode"],
            is_automated_complete=True,
            is_manual_complete=spec.get("is_manual_complete", False),
            task_payload_snapshot=spec.get("payload", {}),
            rubric_criteria_snapshot=spec["criteria"],
            rubric_metadata_snapshot=spec.get("rubric_metadata", {}),
            submission_payload_snapshot=spec.get(
                "submission_payload",
                {"response_text": "Answer", "format": "markdown"},
            ),
            evaluator_version="v1.0.0",
            schema_version=1,
            assignment_status=spec.get(
                "assignment_status", ReviewAssignmentStatus.UNASSIGNED
            ),
            assigned_reviewer_id=spec.get("assigned_reviewer_id"),
        )
        db.add(te)
        db.flush()
        task_evals.append(te)

    return attempt, run, task_evals


# ==============================================================================
# Manual-Only & Semi-Automated Submission + Candidate Results Privacy
# ==============================================================================


def test_submit_manual_review_finalizes_task_completes_run_and_preserves_privacy(
    client: TestClient, db: Session
) -> None:
    rev, rev_headers = _create_user(db, email="srev1@nextround.in", role="reviewer")
    cand, cand_headers = _create_user(db, email="scand1@nextround.in", role="user")

    attempt, run, [te] = _create_run_with_tasks(
        db,
        candidate=cand,
        tasks_spec=[
            {
                "identifier": "task-manual",
                "evaluation_mode": EvaluationMode.RUBRIC_MANUAL,
                "criteria": [
                    {"criterion_id": "c1", "name": "Clarity", "description": "Clear"},
                    {"criterion_id": "c2", "name": "Depth", "description": "Deep"},
                ],
                "rubric_metadata": {"reviewer_instructions": "Check tradeoffs"},
            }
        ],
    )
    db.commit()

    # Claim and create complete draft
    assert (
        client.post(
            f"/api/v1/reviews/tasks/{te.id}/claim", headers=rev_headers
        ).status_code
        == status.HTTP_200_OK
    )
    draft_res = client.post(
        f"/api/v1/reviews/tasks/{te.id}/drafts",
        headers=rev_headers,
        json={
            "candidate_feedback": "Well structured response.",
            "internal_notes": "PRIVATE_INTERNAL_NOTE_123",
            "criterion_reviews": [
                {
                    "criterion_id": "c1",
                    "determination": "MET",
                    "reviewer_comments": "PRIVATE_COMMENT_C1",
                },
                {
                    "criterion_id": "c2",
                    "determination": "PARTIALLY_MET",
                    "reviewer_comments": "PRIVATE_COMMENT_C2",
                },
            ],
        },
    )
    assert draft_res.status_code == status.HTTP_201_CREATED
    review_id = draft_res.json()["id"]

    # Submit draft
    sub_res = client.post(
        f"/api/v1/reviews/drafts/{review_id}/submit", headers=rev_headers
    )
    assert sub_res.status_code == status.HTTP_200_OK
    sub_body = sub_res.json()
    assert sub_body["review"]["status"] == "SUBMITTED"
    assert sub_body["review"]["revision"] == 1
    assert sub_body["task_evaluation_id"] == str(te.id)
    assert sub_body["assignment_status"] == "FINALIZED"
    assert sub_body["is_manual_complete"] is True
    assert sub_body["evaluation_run_status"] == "COMPLETED"
    submitted_at_1 = sub_body["submitted_at"]

    # Idempotent repeated submission returns 200 without mutating or creating revision
    sub_res_2 = client.post(
        f"/api/v1/reviews/drafts/{review_id}/submit", headers=rev_headers
    )
    assert sub_res_2.status_code == status.HTTP_200_OK
    assert sub_res_2.json()["submitted_at"] == submitted_at_1
    assert sub_res_2.json()["review"]["revision"] == 1
    assert (
        db.query(ManualReview).filter(ManualReview.task_evaluation_id == te.id).count()
        == 1
    )

    # PATCH after submission returns 409
    assert (
        client.patch(
            f"/api/v1/reviews/drafts/{review_id}",
            headers=rev_headers,
            json={"candidate_feedback": "Mutate"},
        ).status_code
        == status.HTTP_409_CONFLICT
    )

    # Verify DB state for run and attempt
    db.expire_all()
    refreshed_run = db.get(EvaluationRun, run.id)
    refreshed_attempt = db.get(AssessmentAttempt, attempt.id)
    assert (
        refreshed_run is not None
        and refreshed_run.status == EvaluationRunStatus.COMPLETED
    )
    assert refreshed_run.completed_at is not None
    assert (
        refreshed_attempt is not None
        and refreshed_attempt.status == AttemptStatus.EVALUATED
    )

    # Candidate-facing results expose generic rationale + candidate_feedback, zero private data
    cand_res = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results/tasks",
        headers=cand_headers,
    )
    assert cand_res.status_code == status.HTTP_200_OK
    cand_body = cand_res.json()
    assert cand_body["summary"]["is_final"] is True
    assert cand_body["summary"]["evaluation_status"] == "COMPLETED"
    assert cand_body["tasks"][0]["candidate_feedback"] == "Well structured response."
    assert all(
        c["rationale"] == "Evaluated via manual review."
        for c in cand_body["tasks"][0]["criteria"]
    )
    assert "PRIVATE_INTERNAL_NOTE_123" not in cand_res.text
    assert "PRIVATE_COMMENT_C1" not in cand_res.text
    assert "PRIVATE_COMMENT_C2" not in cand_res.text
    assert str(rev.id) not in cand_res.text


def test_submit_semi_automated_preserves_automated_criteria(
    client: TestClient, db: Session
) -> None:
    _, rev_headers = _create_user(db, email="srev_semi@nextround.in", role="reviewer")
    cand, cand_headers = _create_user(db, email="scand_semi@nextround.in", role="user")

    attempt, _, [te] = _create_run_with_tasks(
        db,
        candidate=cand,
        tasks_spec=[
            {
                "identifier": "task-semi",
                "task_type": TaskType.MULTIPLE_CHOICE,
                "evaluation_mode": EvaluationMode.RUBRIC_SEMI_AUTOMATED,
                "payload": {
                    "choices": [{"id": "a", "text": "A"}, {"id": "b", "text": "B"}]
                },
                "submission_payload": {"selected_option_ids": ["b"]},
                "criteria": [
                    {
                        "criterion_id": "crit-auto",
                        "name": "Auto",
                        "description": "Auto check",
                        "is_automated": True,
                    },
                    {
                        "criterion_id": "crit-manual",
                        "name": "Manual",
                        "description": "Manual check",
                    },
                ],
                "rubric_metadata": {"correct_option_ids": ["b"]},
            }
        ],
    )
    auto_ce = CriterionEvaluation(
        task_evaluation_id=te.id,
        criterion_id="crit-auto",
        determination=CriterionDetermination.MET,
        rationale="Selected the correct option.",
        observed_facts={"attempted": True, "selected_count": 1},
        is_final=True,
    )
    db.add(auto_ce)
    db.commit()

    assert (
        client.post(
            f"/api/v1/reviews/tasks/{te.id}/claim", headers=rev_headers
        ).status_code
        == status.HTTP_200_OK
    )
    draft_res = client.post(
        f"/api/v1/reviews/tasks/{te.id}/drafts",
        headers=rev_headers,
        json={
            "candidate_feedback": "Good justification.",
            "criterion_reviews": [
                {
                    "criterion_id": "crit-manual",
                    "determination": "MET",
                    "reviewer_comments": "PRIVATE_SEMI_COMMENT",
                }
            ],
        },
    )
    assert draft_res.status_code == status.HTTP_201_CREATED
    review_id = draft_res.json()["id"]

    sub_res = client.post(
        f"/api/v1/reviews/drafts/{review_id}/submit", headers=rev_headers
    )
    assert sub_res.status_code == status.HTTP_200_OK
    assert sub_res.json()["evaluation_run_status"] == "COMPLETED"

    # Automated CriterionEvaluation is preserved
    db.expire_all()
    ce = db.get(CriterionEvaluation, auto_ce.id)
    assert ce is not None
    assert ce.determination == CriterionDetermination.MET
    assert ce.rationale == "Selected the correct option."

    cand_res = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results/tasks",
        headers=cand_headers,
    )
    assert cand_res.status_code == status.HTTP_200_OK
    crits = {c["criterion_id"]: c for c in cand_res.json()["tasks"][0]["criteria"]}
    assert crits["crit-auto"]["rationale"] == "Selected the correct option."
    assert crits["crit-manual"]["rationale"] == "Evaluated via manual review."
    assert "PRIVATE_SEMI_COMMENT" not in cand_res.text


# ==============================================================================
# Validation, Zero-Criteria, Auth, Ownership, Self-Review, & Superseded Runs
# ==============================================================================


def test_submit_validation_incomplete_criteria_and_rollback(
    client: TestClient, db: Session
) -> None:
    rev, rev_headers = _create_user(db, email="srev_val@nextround.in", role="reviewer")
    cand, _ = _create_user(db, email="scand_val@nextround.in", role="user")

    attempt, run, [te] = _create_run_with_tasks(
        db,
        candidate=cand,
        tasks_spec=[
            {
                "identifier": "task-val",
                "evaluation_mode": EvaluationMode.RUBRIC_MANUAL,
                "criteria": [
                    {"criterion_id": "c1", "name": "C1", "description": "D1"},
                    {"criterion_id": "c2", "name": "C2", "description": "D2"},
                ],
                "assignment_status": ReviewAssignmentStatus.IN_REVIEW,
                "assigned_reviewer_id": rev.id,
            }
        ],
    )
    db.commit()

    # Draft only covers c1 (missing c2)
    draft_res = client.post(
        f"/api/v1/reviews/tasks/{te.id}/drafts",
        headers=rev_headers,
        json={"criterion_reviews": [{"criterion_id": "c1", "determination": "MET"}]},
    )
    assert draft_res.status_code == status.HTTP_201_CREATED
    review_id = uuid.UUID(draft_res.json()["id"])

    sub_res = client.post(
        f"/api/v1/reviews/drafts/{review_id}/submit", headers=rev_headers
    )
    assert sub_res.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    db.expire_all()
    persisted_rev = db.get(ManualReview, review_id)
    persisted_te = db.get(TaskEvaluation, te.id)
    persisted_run = db.get(EvaluationRun, run.id)
    persisted_attempt = db.get(AssessmentAttempt, attempt.id)
    assert (
        persisted_rev is not None and persisted_rev.status == ManualReviewStatus.DRAFT
    )
    assert persisted_te is not None and persisted_te.is_manual_complete is False
    assert (
        persisted_run is not None
        and persisted_run.status == EvaluationRunStatus.AWAITING_MANUAL_REVIEW
    )
    assert (
        persisted_attempt is not None
        and persisted_attempt.status == AttemptStatus.MANUAL_REVIEW_PENDING
    )


def test_submit_zero_required_manual_criteria_allowed(
    client: TestClient, db: Session
) -> None:
    rev, rev_headers = _create_user(db, email="srev_zero@nextround.in", role="reviewer")
    cand, _ = _create_user(db, email="scand_zero@nextround.in", role="user")

    _, _, [te] = _create_run_with_tasks(
        db,
        candidate=cand,
        tasks_spec=[
            {
                "identifier": "task-zero",
                "evaluation_mode": EvaluationMode.RUBRIC_MANUAL,
                "criteria": [],
                "assignment_status": ReviewAssignmentStatus.IN_REVIEW,
                "assigned_reviewer_id": rev.id,
            }
        ],
    )
    db.commit()

    draft_res = client.post(
        f"/api/v1/reviews/tasks/{te.id}/drafts",
        headers=rev_headers,
        json={"candidate_feedback": "Zero criteria review", "criterion_reviews": []},
    )
    assert draft_res.status_code == status.HTTP_201_CREATED
    review_id = draft_res.json()["id"]

    sub_res = client.post(
        f"/api/v1/reviews/drafts/{review_id}/submit", headers=rev_headers
    )
    assert sub_res.status_code == status.HTTP_200_OK
    assert sub_res.json()["evaluation_run_status"] == "COMPLETED"


def test_submit_auth_non_owner_self_review_and_superseded_run(
    client: TestClient, db: Session
) -> None:
    rev1, rev1_headers = _create_user(db, email="srev_a@nextround.in", role="reviewer")
    _, rev2_headers = _create_user(db, email="srev_b@nextround.in", role="reviewer")
    _, user_headers = _create_user(db, email="suser_only@nextround.in", role="user")
    cand, _ = _create_user(db, email="scand_x@nextround.in", role="user")

    # 1. Normal task + draft owned by rev1
    _, _, [te] = _create_run_with_tasks(
        db,
        candidate=cand,
        tasks_spec=[
            {
                "identifier": "task-1",
                "evaluation_mode": EvaluationMode.RUBRIC_MANUAL,
                "criteria": [{"criterion_id": "c1", "name": "C1", "description": "D"}],
                "assignment_status": ReviewAssignmentStatus.IN_REVIEW,
                "assigned_reviewer_id": rev1.id,
            }
        ],
    )
    draft = ManualReview(
        task_evaluation_id=te.id,
        reviewer_id=rev1.id,
        revision=1,
        status=ManualReviewStatus.DRAFT,
    )
    db.add(draft)
    db.flush()
    db.add(
        ManualCriterionReview(
            manual_review_id=draft.id,
            criterion_id="c1",
            determination=CriterionDetermination.MET,
            reviewer_comments="ok",
        )
    )

    # 2. Self-review draft (bypassing claim API directly in DB)
    _, _, [te_self] = _create_run_with_tasks(
        db,
        candidate=rev1,
        tasks_spec=[
            {
                "identifier": "task-self",
                "evaluation_mode": EvaluationMode.RUBRIC_MANUAL,
                "criteria": [{"criterion_id": "c1", "name": "C1", "description": "D"}],
                "assignment_status": ReviewAssignmentStatus.IN_REVIEW,
                "assigned_reviewer_id": rev1.id,
            }
        ],
    )
    self_draft = ManualReview(
        task_evaluation_id=te_self.id,
        reviewer_id=rev1.id,
        revision=1,
        status=ManualReviewStatus.DRAFT,
    )
    db.add(self_draft)

    # 3. Superseded run draft
    attempt_sup, _, [te_sup] = _create_run_with_tasks(
        db,
        candidate=cand,
        run_number=1,
        tasks_spec=[
            {
                "identifier": "task-sup",
                "evaluation_mode": EvaluationMode.RUBRIC_MANUAL,
                "criteria": [{"criterion_id": "c1", "name": "C1", "description": "D"}],
                "assignment_status": ReviewAssignmentStatus.IN_REVIEW,
                "assigned_reviewer_id": rev1.id,
            }
        ],
    )
    sup_draft = ManualReview(
        task_evaluation_id=te_sup.id,
        reviewer_id=rev1.id,
        revision=1,
        status=ManualReviewStatus.DRAFT,
    )
    db.add(sup_draft)
    _create_run_with_tasks(
        db,
        candidate=cand,
        attempt=attempt_sup,
        run_number=2,
        run_status=EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
        tasks_spec=[
            {
                "identifier": "task-sup",
                "evaluation_mode": EvaluationMode.RUBRIC_MANUAL,
                "criteria": [{"criterion_id": "c1", "name": "C1", "description": "D"}],
            }
        ],
    )
    db.commit()

    # Unauthenticated / non-reviewer / non-owner
    assert (
        client.post(f"/api/v1/reviews/drafts/{draft.id}/submit").status_code
        == status.HTTP_401_UNAUTHORIZED
    )
    assert (
        client.post(
            f"/api/v1/reviews/drafts/{draft.id}/submit", headers=user_headers
        ).status_code
        == status.HTTP_403_FORBIDDEN
    )
    assert (
        client.post(
            f"/api/v1/reviews/drafts/{draft.id}/submit", headers=rev2_headers
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert (
        client.post(
            f"/api/v1/reviews/drafts/{uuid.uuid4()}/submit", headers=rev1_headers
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )

    # Self-review -> 409
    assert (
        client.post(
            f"/api/v1/reviews/drafts/{self_draft.id}/submit", headers=rev1_headers
        ).status_code
        == status.HTTP_409_CONFLICT
    )

    # Superseded run -> 404
    assert (
        client.post(
            f"/api/v1/reviews/drafts/{sup_draft.id}/submit", headers=rev1_headers
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )


# ==============================================================================
# Multi-Task & Mixed Automated/Manual Run Completion + Atomic Rollback
# ==============================================================================


def test_mixed_and_multi_task_run_completion_waits_for_all_tasks(
    client: TestClient, db: Session
) -> None:
    rev1, rev1_headers = _create_user(db, email="mrev1@nextround.in", role="reviewer")
    rev2, rev2_headers = _create_user(db, email="mrev2@nextround.in", role="reviewer")
    cand, cand_headers = _create_user(db, email="mcand@nextround.in", role="user")

    attempt, run, [te_auto, te_man1, te_man2] = _create_run_with_tasks(
        db,
        candidate=cand,
        tasks_spec=[
            {
                "identifier": "task-auto",
                "task_type": TaskType.MULTIPLE_CHOICE,
                "evaluation_mode": EvaluationMode.AUTOMATED,
                "criteria": [
                    {"criterion_id": "ca", "name": "Auto", "description": "A"}
                ],
                "is_manual_complete": True,
            },
            {
                "identifier": "task-man-1",
                "evaluation_mode": EvaluationMode.RUBRIC_MANUAL,
                "criteria": [{"criterion_id": "cm1", "name": "M1", "description": "M"}],
                "assignment_status": ReviewAssignmentStatus.IN_REVIEW,
                "assigned_reviewer_id": rev1.id,
            },
            {
                "identifier": "task-man-2",
                "evaluation_mode": EvaluationMode.RUBRIC_MANUAL,
                "criteria": [{"criterion_id": "cm2", "name": "M2", "description": "M"}],
                "assignment_status": ReviewAssignmentStatus.IN_REVIEW,
                "assigned_reviewer_id": rev2.id,
            },
        ],
    )
    db.flush()
    db.add(
        CriterionEvaluation(
            task_evaluation_id=te_auto.id,
            criterion_id="ca",
            determination=CriterionDetermination.MET,
            rationale="Selected the correct option.",
            observed_facts={"attempted": True},
            is_final=True,
        )
    )
    db.commit()

    d1 = client.post(
        f"/api/v1/reviews/tasks/{te_man1.id}/drafts",
        headers=rev1_headers,
        json={"criterion_reviews": [{"criterion_id": "cm1", "determination": "MET"}]},
    ).json()["id"]
    d2 = client.post(
        f"/api/v1/reviews/tasks/{te_man2.id}/drafts",
        headers=rev2_headers,
        json={
            "criterion_reviews": [{"criterion_id": "cm2", "determination": "NOT_MET"}]
        },
    ).json()["id"]

    # Submit first manual task -> run stays AWAITING_MANUAL_REVIEW
    s1 = client.post(f"/api/v1/reviews/drafts/{d1}/submit", headers=rev1_headers)
    assert s1.status_code == status.HTTP_200_OK
    assert s1.json()["is_manual_complete"] is True
    assert s1.json()["evaluation_run_status"] == "AWAITING_MANUAL_REVIEW"

    db.expire_all()
    refreshed_attempt_mid = db.get(AssessmentAttempt, attempt.id)
    assert refreshed_attempt_mid is not None
    assert refreshed_attempt_mid.status == AttemptStatus.MANUAL_REVIEW_PENDING

    # Candidate results show auto + man1 final, man2 pending, overall is_final=False
    mid_res = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results/tasks",
        headers=cand_headers,
    ).json()
    assert mid_res["summary"]["is_final"] is False
    assert mid_res["summary"]["evaluated_tasks"] == 2

    # Submit second manual task -> run transitions to COMPLETED, attempt to EVALUATED
    s2 = client.post(f"/api/v1/reviews/drafts/{d2}/submit", headers=rev2_headers)
    assert s2.status_code == status.HTTP_200_OK
    assert s2.json()["evaluation_run_status"] == "COMPLETED"

    db.expire_all()
    assert db.get(EvaluationRun, run.id).status == EvaluationRunStatus.COMPLETED  # type: ignore[union-attr]
    assert db.get(AssessmentAttempt, attempt.id).status == AttemptStatus.EVALUATED  # type: ignore[union-attr]

    final_res = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results/tasks",
        headers=cand_headers,
    ).json()
    assert final_res["summary"]["is_final"] is True
    assert final_res["summary"]["evaluated_tasks"] == 3


def test_submit_rolls_back_completely_on_run_transition_failure(
    client: TestClient, db: Session
) -> None:
    rev, rev_headers = _create_user(db, email="srev_rb@nextround.in", role="reviewer")
    cand, _ = _create_user(db, email="scand_rb@nextround.in", role="user")

    attempt, run, [te] = _create_run_with_tasks(
        db,
        candidate=cand,
        tasks_spec=[
            {
                "identifier": "task-rb",
                "evaluation_mode": EvaluationMode.RUBRIC_MANUAL,
                "criteria": [{"criterion_id": "c1", "name": "C1", "description": "D"}],
                "assignment_status": ReviewAssignmentStatus.IN_REVIEW,
                "assigned_reviewer_id": rev.id,
            }
        ],
    )
    db.commit()

    attempt_id = attempt.id
    run_id = run.id
    te_id = te.id

    draft_id = uuid.UUID(
        client.post(
            f"/api/v1/reviews/tasks/{te_id}/drafts",
            headers=rev_headers,
            json={
                "criterion_reviews": [{"criterion_id": "c1", "determination": "MET"}]
            },
        ).json()["id"]
    )

    with patch(
        "app.repositories.evaluation.TaskEvaluationRepository.conditional_complete_run_and_attempt",
        return_value=False,
    ):
        res = client.post(
            f"/api/v1/reviews/drafts/{draft_id}/submit", headers=rev_headers
        )
        assert res.status_code == status.HTTP_409_CONFLICT

    db.expire_all()
    persisted_rev = db.get(ManualReview, draft_id)
    persisted_te = db.get(TaskEvaluation, te_id)
    persisted_run = db.get(EvaluationRun, run_id)
    persisted_attempt = db.get(AssessmentAttempt, attempt_id)
    assert (
        persisted_rev is not None and persisted_rev.status == ManualReviewStatus.DRAFT
    )
    assert persisted_te is not None and persisted_te.is_manual_complete is False
    assert (
        persisted_run is not None
        and persisted_run.status == EvaluationRunStatus.AWAITING_MANUAL_REVIEW
    )
    assert (
        persisted_attempt is not None
        and persisted_attempt.status == AttemptStatus.MANUAL_REVIEW_PENDING
    )


# ==============================================================================
# Phase 4.4.5c: Manual & Semi-Automated Finalization + Evidence Projection
# ==============================================================================


def _attach_competency_to_task(db: Session, task_id: uuid.UUID) -> uuid.UUID:
    from app.models.competency import Competency, CompetencyDimension
    from app.models.skill import Skill

    uid = uuid.uuid4().hex[:6]
    skill = Skill(canonical_name=f"RevSkill {uid}", category="backend")
    db.add(skill)
    db.flush()

    comp = Competency(
        identifier=f"rev-comp-{uid}",
        name=f"RevComp {uid}",
        description="Competency for manual review projection tests.",
        dimension=CompetencyDimension.KNOWLEDGE,
        skill_id=skill.id,
    )
    db.add(comp)
    db.flush()

    task = db.get(AssessmentTask, task_id)
    assert task is not None
    task.competency_id = comp.id
    db.flush()
    return skill.id


def test_submit_manual_only_final_task_projects_assessment_evidence(
    client: TestClient, db: Session
) -> None:
    from app.models.candidate_skill import CandidateSkill, CandidateSkillEvidence
    from app.models.evidence_item import EvidenceItem
    from app.models.evidence_source import EvidenceSource
    from app.models.verification_result import VerificationOutcome, VerificationResult

    rev, rev_headers = _create_user(
        db, email="rev_proj_1@nextround.in", role="reviewer"
    )
    cand, _ = _create_user(db, email="cand_proj_1@nextround.in", role="user")

    attempt, run, [te] = _create_run_with_tasks(
        db,
        candidate=cand,
        tasks_spec=[
            {
                "identifier": "manual-proj-task",
                "evaluation_mode": EvaluationMode.RUBRIC_MANUAL,
                "criteria": [{"id": "c1", "name": "Clarity", "description": "D"}],
                "assignment_status": ReviewAssignmentStatus.IN_REVIEW,
                "assigned_reviewer_id": rev.id,
            }
        ],
    )
    skill_id = _attach_competency_to_task(db, te.task_id)
    db.commit()

    draft_id = client.post(
        f"/api/v1/reviews/tasks/{te.id}/drafts",
        headers=rev_headers,
        json={"criterion_reviews": [{"criterion_id": "c1", "determination": "MET"}]},
    ).json()["id"]

    res = client.post(f"/api/v1/reviews/drafts/{draft_id}/submit", headers=rev_headers)
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["evaluation_run_status"] == "COMPLETED"

    db.expire_all()
    sources = (
        db.query(EvidenceSource)
        .filter(
            EvidenceSource.source_uri
            == f"nextround://assessments/attempts/{attempt.id}"
        )
        .all()
    )
    assert len(sources) == 1
    items = (
        db.query(EvidenceItem)
        .filter(EvidenceItem.evidence_source_id == sources[0].id)
        .all()
    )
    assert len(items) == 1
    assert items[0].observed_data["outcome"] == VerificationOutcome.SUPPORTED.value
    assert items[0].observed_data["criterion_determinations"] == [
        {"criterion_id": "c1", "source": "MANUAL", "determination": "MET"}
    ]

    vrs = (
        db.query(VerificationResult)
        .filter(VerificationResult.evidence_source_id == sources[0].id)
        .all()
    )
    assert len(vrs) == 1
    assert vrs[0].outcome == VerificationOutcome.SUPPORTED

    cs = (
        db.query(CandidateSkill)
        .filter(CandidateSkill.user_id == cand.id, CandidateSkill.skill_id == skill_id)
        .first()
    )
    assert cs is not None
    links = (
        db.query(CandidateSkillEvidence)
        .filter(CandidateSkillEvidence.candidate_skill_id == cs.id)
        .all()
    )
    assert len(links) == 1


def test_submit_semi_automated_projects_both_automated_and_manual_determinations(
    client: TestClient, db: Session
) -> None:
    from app.models.evidence_item import EvidenceItem
    from app.models.evidence_source import EvidenceSource
    from app.models.verification_result import VerificationOutcome, VerificationResult

    rev, rev_headers = _create_user(
        db, email="rev_semi_proj@nextround.in", role="reviewer"
    )
    cand, _ = _create_user(db, email="cand_semi_proj@nextround.in", role="user")

    attempt, run, [te] = _create_run_with_tasks(
        db,
        candidate=cand,
        tasks_spec=[
            {
                "identifier": "semi-proj-task",
                "evaluation_mode": EvaluationMode.RUBRIC_SEMI_AUTOMATED,
                "criteria": [
                    {"id": "c_auto", "name": "Auto", "description": "D"},
                    {"id": "c_man", "name": "Manual", "description": "D"},
                ],
                "rubric_metadata": {"automated_criterion_ids": ["c_auto"]},
                "assignment_status": ReviewAssignmentStatus.IN_REVIEW,
                "assigned_reviewer_id": rev.id,
            }
        ],
    )
    _attach_competency_to_task(db, te.task_id)
    db.add(
        CriterionEvaluation(
            task_evaluation_id=te.id,
            criterion_id="c_auto",
            determination=CriterionDetermination.MET,
            rationale="Automated check passed.",
            is_final=True,
        )
    )
    db.commit()

    draft_id = client.post(
        f"/api/v1/reviews/tasks/{te.id}/drafts",
        headers=rev_headers,
        json={
            "criterion_reviews": [{"criterion_id": "c_man", "determination": "NOT_MET"}]
        },
    ).json()["id"]

    res = client.post(f"/api/v1/reviews/drafts/{draft_id}/submit", headers=rev_headers)
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["evaluation_run_status"] == "COMPLETED"

    db.expire_all()
    source = (
        db.query(EvidenceSource)
        .filter(
            EvidenceSource.source_uri
            == f"nextround://assessments/attempts/{attempt.id}"
        )
        .one()
    )
    item = (
        db.query(EvidenceItem)
        .filter(EvidenceItem.evidence_source_id == source.id)
        .one()
    )
    assert item.observed_data["criterion_determinations"] == [
        {"criterion_id": "c_auto", "source": "AUTOMATED", "determination": "MET"},
        {"criterion_id": "c_man", "source": "MANUAL", "determination": "NOT_MET"},
    ]
    assert item.observed_data["outcome"] == VerificationOutcome.INCONCLUSIVE.value
    vr = (
        db.query(VerificationResult)
        .filter(VerificationResult.evidence_source_id == source.id)
        .one()
    )
    assert vr.outcome == VerificationOutcome.INCONCLUSIVE


def test_submit_multiple_manual_tasks_projects_only_on_final_task(
    client: TestClient, db: Session
) -> None:
    from app.models.evidence_item import EvidenceItem
    from app.models.evidence_source import EvidenceSource
    from app.models.verification_result import VerificationResult

    rev, rev_headers = _create_user(
        db, email="rev_multi_proj@nextround.in", role="reviewer"
    )
    cand, _ = _create_user(db, email="cand_multi_proj@nextround.in", role="user")

    attempt, run, [te1, te2] = _create_run_with_tasks(
        db,
        candidate=cand,
        tasks_spec=[
            {
                "identifier": "multi-1",
                "evaluation_mode": EvaluationMode.RUBRIC_MANUAL,
                "criteria": [{"id": "c1", "name": "C1", "description": "D"}],
                "assignment_status": ReviewAssignmentStatus.IN_REVIEW,
                "assigned_reviewer_id": rev.id,
            },
            {
                "identifier": "multi-2",
                "evaluation_mode": EvaluationMode.RUBRIC_MANUAL,
                "criteria": [{"id": "c2", "name": "C2", "description": "D"}],
                "assignment_status": ReviewAssignmentStatus.IN_REVIEW,
                "assigned_reviewer_id": rev.id,
            },
        ],
    )
    _attach_competency_to_task(db, te1.task_id)
    _attach_competency_to_task(db, te2.task_id)
    db.commit()

    d1 = client.post(
        f"/api/v1/reviews/tasks/{te1.id}/drafts",
        headers=rev_headers,
        json={"criterion_reviews": [{"criterion_id": "c1", "determination": "MET"}]},
    ).json()["id"]
    d2 = client.post(
        f"/api/v1/reviews/tasks/{te2.id}/drafts",
        headers=rev_headers,
        json={"criterion_reviews": [{"criterion_id": "c2", "determination": "MET"}]},
    ).json()["id"]

    # Submit task 1: run remains AWAITING_MANUAL_REVIEW, zero evidence projected
    r1 = client.post(f"/api/v1/reviews/drafts/{d1}/submit", headers=rev_headers)
    assert r1.status_code == status.HTTP_200_OK
    assert r1.json()["evaluation_run_status"] == "AWAITING_MANUAL_REVIEW"

    db.expire_all()
    assert db.query(EvidenceSource).count() == 0
    assert db.query(EvidenceItem).count() == 0
    assert db.query(VerificationResult).count() == 0

    # Submit task 2: run completes and projects both tasks
    r2 = client.post(f"/api/v1/reviews/drafts/{d2}/submit", headers=rev_headers)
    assert r2.status_code == status.HTTP_200_OK
    assert r2.json()["evaluation_run_status"] == "COMPLETED"

    db.expire_all()
    source = (
        db.query(EvidenceSource)
        .filter(
            EvidenceSource.source_uri
            == f"nextround://assessments/attempts/{attempt.id}"
        )
        .one()
    )
    assert (
        db.query(EvidenceItem)
        .filter(EvidenceItem.evidence_source_id == source.id)
        .count()
        == 2
    )
    assert (
        db.query(VerificationResult)
        .filter(VerificationResult.evidence_source_id == source.id)
        .count()
        == 2
    )


def test_submit_projection_failure_rolls_back_review_and_finalization(
    tmp_path: Any,
) -> None:
    import pytest
    from sqlalchemy import create_engine, event
    from sqlalchemy.orm import sessionmaker

    from app.db.session import Base
    from app.models.evidence_item import EvidenceItem
    from app.models.evidence_source import EvidenceSource
    from app.models.verification_result import VerificationResult
    from app.services.assessment_evidence_projection_service import (
        AssessmentProjectionError,
    )
    from app.services.review_service import ReviewService

    db_file = tmp_path / "review_projection_rollback.db"
    isolated_engine = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(isolated_engine, "connect")
    def _do_connect(dbapi_conn: Any, _: Any) -> None:
        dbapi_conn.isolation_level = None

    @event.listens_for(isolated_engine, "begin")
    def _do_begin(conn: Any) -> None:
        conn.exec_driver_sql("BEGIN")

    Base.metadata.create_all(bind=isolated_engine)
    session_factory = sessionmaker(
        bind=isolated_engine, autocommit=False, autoflush=False
    )

    s = session_factory()
    try:
        rev, _ = _create_user(s, email="rev_rb_proj@nextround.in", role="reviewer")
        cand, _ = _create_user(s, email="cand_rb_proj@nextround.in", role="user")

        attempt, run, [te] = _create_run_with_tasks(
            s,
            candidate=cand,
            tasks_spec=[
                {
                    "identifier": "rb-proj-task",
                    "evaluation_mode": EvaluationMode.RUBRIC_MANUAL,
                    "criteria": [{"id": "c1", "name": "C1", "description": "D"}],
                    "assignment_status": ReviewAssignmentStatus.IN_REVIEW,
                    "assigned_reviewer_id": rev.id,
                }
            ],
        )
        _attach_competency_to_task(s, te.task_id)
        draft = ManualReview(
            task_evaluation_id=te.id,
            reviewer_id=rev.id,
            revision=1,
            status=ManualReviewStatus.DRAFT,
        )
        s.add(draft)
        s.flush()
        s.add(
            ManualCriterionReview(
                manual_review_id=draft.id,
                criterion_id="c1",
                determination=CriterionDetermination.MET,
                reviewer_comments="ok",
            )
        )
        s.commit()

        draft_id = draft.id
        te_id = te.id
        run_id = run.id
        attempt_id = attempt.id
        rev_id = rev.id

        with (
            patch(
                "app.services.assessment_evidence_projection_service.AssessmentEvidenceProjectionService.project_completed_run",
                side_effect=AssessmentProjectionError("Simulated projection failure"),
            ),
            pytest.raises(
                AssessmentProjectionError, match="Simulated projection failure"
            ),
        ):
            ReviewService(s).submit_review(review_id=draft_id, reviewer_id=rev_id)

        # Outer transaction must be rolled back (not active)
        assert s.in_transaction() is False

        # Same session can be safely queried/reused without committing partial state
        persisted_rev = s.get(ManualReview, draft_id)
        persisted_te = s.get(TaskEvaluation, te_id)
        persisted_run = s.get(EvaluationRun, run_id)
        persisted_attempt = s.get(AssessmentAttempt, attempt_id)
        assert (
            persisted_rev is not None
            and persisted_rev.status == ManualReviewStatus.DRAFT
        )
        assert persisted_te is not None and persisted_te.is_manual_complete is False
        assert (
            persisted_run is not None
            and persisted_run.status == EvaluationRunStatus.AWAITING_MANUAL_REVIEW
        )
        assert (
            persisted_attempt is not None
            and persisted_attempt.status == AttemptStatus.MANUAL_REVIEW_PENDING
        )
        assert s.query(EvidenceSource).count() == 0
        assert s.query(EvidenceItem).count() == 0
        assert s.query(VerificationResult).count() == 0
    finally:
        s.close()
        isolated_engine.dispose()


def test_submit_duplicate_idempotent_does_not_duplicate_evidence(
    client: TestClient, db: Session
) -> None:
    from app.models.evidence_item import EvidenceItem
    from app.models.evidence_source import EvidenceSource
    from app.models.verification_result import VerificationResult

    rev, rev_headers = _create_user(
        db, email="rev_dup_proj@nextround.in", role="reviewer"
    )
    cand, _ = _create_user(db, email="cand_dup_proj@nextround.in", role="user")

    attempt, run, [te] = _create_run_with_tasks(
        db,
        candidate=cand,
        tasks_spec=[
            {
                "identifier": "dup-proj-task",
                "evaluation_mode": EvaluationMode.RUBRIC_MANUAL,
                "criteria": [{"id": "c1", "name": "C1", "description": "D"}],
                "assignment_status": ReviewAssignmentStatus.IN_REVIEW,
                "assigned_reviewer_id": rev.id,
            }
        ],
    )
    _attach_competency_to_task(db, te.task_id)
    db.commit()

    draft_id = client.post(
        f"/api/v1/reviews/tasks/{te.id}/drafts",
        headers=rev_headers,
        json={"criterion_reviews": [{"criterion_id": "c1", "determination": "MET"}]},
    ).json()["id"]

    r1 = client.post(f"/api/v1/reviews/drafts/{draft_id}/submit", headers=rev_headers)
    r2 = client.post(f"/api/v1/reviews/drafts/{draft_id}/submit", headers=rev_headers)
    assert r1.status_code == status.HTTP_200_OK
    assert r2.status_code == status.HTTP_200_OK
    assert r1.json()["evaluation_run_status"] == "COMPLETED"
    assert r2.json()["evaluation_run_status"] == "COMPLETED"

    db.expire_all()
    source = (
        db.query(EvidenceSource)
        .filter(
            EvidenceSource.source_uri
            == f"nextround://assessments/attempts/{attempt.id}"
        )
        .one()
    )
    assert (
        db.query(EvidenceItem)
        .filter(EvidenceItem.evidence_source_id == source.id)
        .count()
        == 1
    )
    assert (
        db.query(VerificationResult)
        .filter(VerificationResult.evidence_source_id == source.id)
        .count()
        == 1
    )
