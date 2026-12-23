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


def _create_definition_and_task(
    db: Session,
    *,
    task_type: TaskType = TaskType.FREE_RESPONSE,
    evaluation_mode: EvaluationMode = EvaluationMode.RUBRIC_MANUAL,
    task_payload: dict[str, Any] | None = None,
    criteria: list[dict[str, Any]] | None = None,
    rubric_metadata: dict[str, Any] | None = None,
) -> tuple[AssessmentDefinition, AssessmentTask]:
    uid = uuid.uuid4().hex[:6]
    definition = AssessmentDefinition(
        identifier=f"rev-def-{uid}",
        version=1,
        title=f"Review Assessment {uid}",
        description="Assessment for review queue and workspace tests.",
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
        task_type=task_type,
        title=f"Task Title {uid}",
        prompt=f"Prompt for {uid}",
        payload=task_payload or {},
        task_metadata={},
    )
    db.add(task)
    db.flush()

    rubric = EvaluationRubric(
        task_id=task.id,
        evaluation_mode=evaluation_mode,
        criteria=criteria
        or [
            {
                "criterion_id": "crit-1",
                "name": "Clarity",
                "description": "Clear technical reasoning.",
                "guidelines": ["Check edge cases"],
            }
        ],
        rubric_metadata=rubric_metadata or {},
    )
    db.add(rubric)
    db.flush()
    return definition, task


def _create_run_with_task_eval(
    db: Session,
    *,
    candidate: User,
    definition: AssessmentDefinition,
    task: AssessmentTask,
    attempt_status: AttemptStatus = AttemptStatus.MANUAL_REVIEW_PENDING,
    run_number: int = 1,
    run_status: EvaluationRunStatus = EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
    evaluation_mode: EvaluationMode = EvaluationMode.RUBRIC_MANUAL,
    assignment_status: ReviewAssignmentStatus = ReviewAssignmentStatus.UNASSIGNED,
    assigned_reviewer_id: uuid.UUID | None = None,
    is_manual_complete: bool = False,
    participation_status: ParticipationStatus = ParticipationStatus.ATTEMPTED,
    task_payload_snapshot: dict[str, Any] | None = None,
    rubric_criteria_snapshot: list[dict[str, Any]] | None = None,
    rubric_metadata_snapshot: dict[str, Any] | None = None,
    submission_payload_snapshot: dict[str, Any] | None = None,
    attempt: AssessmentAttempt | None = None,
    created_offset_seconds: int = 0,
) -> tuple[AssessmentAttempt, EvaluationRun, TaskEvaluation]:
    if attempt is None:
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

    base_ts = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC) + timedelta(
        seconds=created_offset_seconds
    )
    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=run_number,
        status=run_status,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash=f"rhash-{run_number}",
        submission_snapshot_hash=f"shash-{run_number}",
        worker_id="secret-worker-1"
        if run_status == EvaluationRunStatus.RUNNING
        else None,
        lease_token=uuid.uuid4() if run_status == EvaluationRunStatus.RUNNING else None,
        created_at=base_ts,
        updated_at=base_ts,
    )
    db.add(run)
    db.flush()

    te = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task.id,
        assessment_definition_id=definition.id,
        participation_status=participation_status,
        evaluation_mode=evaluation_mode,
        is_automated_complete=True,
        is_manual_complete=is_manual_complete,
        task_payload_snapshot=task_payload_snapshot
        if task_payload_snapshot is not None
        else dict(task.payload or {}),
        rubric_criteria_snapshot=rubric_criteria_snapshot
        if rubric_criteria_snapshot is not None
        else [
            {
                "criterion_id": "crit-1",
                "name": "Clarity",
                "description": "Clear technical reasoning.",
                "guidelines": ["Check edge cases"],
            }
        ],
        rubric_metadata_snapshot=rubric_metadata_snapshot or {},
        submission_payload_snapshot=submission_payload_snapshot
        if submission_payload_snapshot is not None
        else {"response_text": "Candidate response"},
        evaluator_version="v1.0.0",
        schema_version=1,
        assigned_reviewer_id=assigned_reviewer_id,
        assignment_status=assignment_status,
        created_at=base_ts,
        updated_at=base_ts,
    )
    db.add(te)
    db.flush()
    return attempt, run, te


# ==============================================================================
# Authorization & Route Protection
# ==============================================================================


def test_queue_and_workspace_require_reviewer_or_admin(
    client: TestClient, db: Session
) -> None:
    _, user_headers = _create_user(db, email="cand_q@nextround.in", role="user")
    _, inactive_rev_headers = _create_user(
        db, email="inact_rev@nextround.in", role="reviewer", is_active=False
    )
    db.commit()

    assert (
        client.get("/api/v1/reviews/tasks").status_code == status.HTTP_401_UNAUTHORIZED
    )
    assert (
        client.get("/api/v1/reviews/tasks", headers=inactive_rev_headers).status_code
        == status.HTTP_401_UNAUTHORIZED
    )
    assert (
        client.get("/api/v1/reviews/tasks", headers=user_headers).status_code
        == status.HTTP_403_FORBIDDEN
    )

    random_id = uuid.uuid4()
    assert (
        client.get(
            f"/api/v1/reviews/tasks/{random_id}", headers=user_headers
        ).status_code
        == status.HTTP_403_FORBIDDEN
    )


# ==============================================================================
# Queue Filtering, Latest Run, Pagination, and Privacy
# ==============================================================================


def test_queue_filters_latest_run_pagination_and_privacy(
    client: TestClient, db: Session
) -> None:
    reviewer1, rev1_headers = _create_user(
        db, email="rev1@nextround.in", role="reviewer"
    )
    reviewer2, rev2_headers = _create_user(
        db, email="rev2@nextround.in", role="reviewer"
    )
    cand1, _ = _create_user(db, email="cand1_secret@nextround.in", role="user")
    cand2, _ = _create_user(db, email="cand2_secret@nextround.in", role="user")
    cand3, _ = _create_user(db, email="cand3_secret@nextround.in", role="user")

    defn1, task1 = _create_definition_and_task(
        db,
        evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
        rubric_metadata={"secret_key": "never-expose"},
    )
    defn2, task2 = _create_definition_and_task(
        db,
        evaluation_mode=EvaluationMode.RUBRIC_SEMI_AUTOMATED,
    )

    # 1. Eligible unassigned item (Attempt 1, Run 1)
    _, _, te_unassigned = _create_run_with_task_eval(
        db,
        candidate=cand1,
        definition=defn1,
        task=task1,
        assignment_status=ReviewAssignmentStatus.UNASSIGNED,
        created_offset_seconds=1,
    )

    # 2. Eligible item assigned to reviewer1 with a draft by reviewer1 (Attempt 2, Run 1)
    _, _, te_mine = _create_run_with_task_eval(
        db,
        candidate=cand2,
        definition=defn2,
        task=task2,
        evaluation_mode=EvaluationMode.RUBRIC_SEMI_AUTOMATED,
        assignment_status=ReviewAssignmentStatus.IN_REVIEW,
        assigned_reviewer_id=reviewer1.id,
        created_offset_seconds=2,
    )
    my_draft = ManualReview(
        task_evaluation_id=te_mine.id,
        reviewer_id=reviewer1.id,
        revision=1,
        status=ManualReviewStatus.DRAFT,
        internal_notes="My draft note",
    )
    db.add(my_draft)

    # 3. Eligible item assigned to reviewer2 (must NOT expose reviewer2.id!)
    _, _, te_other = _create_run_with_task_eval(
        db,
        candidate=cand3,
        definition=defn1,
        task=task1,
        assignment_status=ReviewAssignmentStatus.IN_REVIEW,
        assigned_reviewer_id=reviewer2.id,
        created_offset_seconds=3,
    )

    # 4. Superseded run: Run 1 is AWAITING_MANUAL_REVIEW, but Run 2 is COMPLETED -> MUST BE EXCLUDED
    cand4, _ = _create_user(db, email="cand4@nextround.in", role="user")
    attempt_superseded, _, te_old = _create_run_with_task_eval(
        db,
        candidate=cand4,
        definition=defn1,
        task=task1,
        run_number=1,
        run_status=EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
        created_offset_seconds=4,
    )
    _create_run_with_task_eval(
        db,
        candidate=cand4,
        definition=defn1,
        task=task1,
        attempt=attempt_superseded,
        attempt_status=AttemptStatus.EVALUATED,
        run_number=2,
        run_status=EvaluationRunStatus.COMPLETED,
        evaluation_mode=EvaluationMode.AUTOMATED,
        is_manual_complete=True,
        created_offset_seconds=5,
    )

    # 5. Manually completed task (even if run status were AWAITING_MANUAL_REVIEW) -> MUST BE EXCLUDED
    cand5, _ = _create_user(db, email="cand5@nextround.in", role="user")
    _create_run_with_task_eval(
        db,
        candidate=cand5,
        definition=defn1,
        task=task1,
        assignment_status=ReviewAssignmentStatus.FINALIZED,
        is_manual_complete=True,
        created_offset_seconds=6,
    )

    # 6. Automated-only task -> MUST BE EXCLUDED
    cand6, _ = _create_user(db, email="cand6@nextround.in", role="user")
    _create_run_with_task_eval(
        db,
        candidate=cand6,
        definition=defn1,
        task=task1,
        run_status=EvaluationRunStatus.COMPLETED,
        evaluation_mode=EvaluationMode.AUTOMATED,
        is_manual_complete=True,
        created_offset_seconds=7,
    )

    db.commit()

    # List all pending items for reviewer1
    res = client.get("/api/v1/reviews/tasks", headers=rev1_headers)
    assert res.status_code == status.HTTP_200_OK
    body = res.json()
    assert body["total"] == 3
    returned_ids = [item["task_evaluation_id"] for item in body["items"]]
    assert returned_ids == [
        str(te_unassigned.id),
        str(te_mine.id),
        str(te_other.id),
    ]
    assert str(te_old.id) not in returned_ids

    # Privacy checks on queue response
    raw_text = res.text
    assert str(reviewer2.id) not in raw_text
    assert str(cand1.id) not in raw_text
    assert "cand1_secret@nextround.in" not in raw_text
    assert "never-expose" not in raw_text
    for item in body["items"]:
        assert "assigned_reviewer_id" not in item

    assert body["items"][0]["is_assigned_to_me"] is False
    assert body["items"][0]["has_my_draft"] is False
    assert body["items"][1]["is_assigned_to_me"] is True
    assert body["items"][1]["has_my_draft"] is True
    assert body["items"][2]["is_assigned_to_me"] is False

    # mine_only=True filter
    mine_res = client.get("/api/v1/reviews/tasks?mine_only=true", headers=rev1_headers)
    assert mine_res.status_code == status.HTTP_200_OK
    mine_body = mine_res.json()
    assert mine_body["total"] == 1
    assert mine_body["items"][0]["task_evaluation_id"] == str(te_mine.id)

    # reviewer2 sees te_other as mine_only
    mine2_res = client.get("/api/v1/reviews/tasks?mine_only=true", headers=rev2_headers)
    assert mine2_res.status_code == status.HTTP_200_OK
    assert mine2_res.json()["total"] == 1
    assert mine2_res.json()["items"][0]["task_evaluation_id"] == str(te_other.id)

    # assignment_status=UNASSIGNED filter
    unassigned_res = client.get(
        "/api/v1/reviews/tasks?assignment_status=UNASSIGNED", headers=rev1_headers
    )
    assert unassigned_res.status_code == status.HTTP_200_OK
    assert unassigned_res.json()["total"] == 1
    assert unassigned_res.json()["items"][0]["task_evaluation_id"] == str(
        te_unassigned.id
    )

    # assessment_definition_id filter
    def2_res = client.get(
        f"/api/v1/reviews/tasks?assessment_definition_id={defn2.id}",
        headers=rev1_headers,
    )
    assert def2_res.status_code == status.HTTP_200_OK
    assert def2_res.json()["total"] == 1
    assert def2_res.json()["items"][0]["task_evaluation_id"] == str(te_mine.id)

    # Pagination limit & offset
    page_res = client.get(
        "/api/v1/reviews/tasks?limit=1&offset=1", headers=rev1_headers
    )
    assert page_res.status_code == status.HTTP_200_OK
    page_body = page_res.json()
    assert page_body["total"] == 3
    assert page_body["limit"] == 1
    assert page_body["offset"] == 1
    assert [i["task_evaluation_id"] for i in page_body["items"]] == [str(te_mine.id)]

    # Invalid bounds rejected with 422
    assert (
        client.get("/api/v1/reviews/tasks?limit=0", headers=rev1_headers).status_code
        == status.HTTP_422_UNPROCESSABLE_CONTENT
    )
    assert (
        client.get("/api/v1/reviews/tasks?limit=101", headers=rev1_headers).status_code
        == status.HTTP_422_UNPROCESSABLE_CONTENT
    )
    assert (
        client.get("/api/v1/reviews/tasks?offset=-1", headers=rev1_headers).status_code
        == status.HTTP_422_UNPROCESSABLE_CONTENT
    )


# ==============================================================================
# Reviewer Workspace, Semi-Automated Read-Only Criteria, & Reviewer Isolation
# ==============================================================================


def test_workspace_manual_semi_automated_privacy_and_reviewer_isolation(
    client: TestClient, db: Session
) -> None:
    reviewer1, rev1_headers = _create_user(
        db, email="wrev1@nextround.in", role="reviewer"
    )
    reviewer2, rev2_headers = _create_user(
        db, email="wrev2@nextround.in", role="reviewer"
    )
    admin_user, admin_headers = _create_user(
        db, email="wadmin@nextround.in", role="admin"
    )
    candidate, _ = _create_user(db, email="wcand_pii@nextround.in", role="user")

    defn, task = _create_definition_and_task(
        db,
        task_type=TaskType.MULTIPLE_CHOICE,
        evaluation_mode=EvaluationMode.RUBRIC_SEMI_AUTOMATED,
        task_payload={
            "choices": [{"id": "opt-a", "text": "A"}, {"id": "opt-b", "text": "B"}],
            "multi_select": False,
            "secret_authoring_field": "should-be-stripped-by-build_candidate_payload",
        },
    )

    criteria_snapshot: list[dict[str, Any]] = [
        {
            "criterion_id": "crit-auto",
            "name": "Auto Check",
            "description": "Option selection.",
            "is_automated": True,
            "guidelines": ["Automated"],
            "authoring_secret": "drop-me",
        },
        {
            "criterion_id": "crit-manual",
            "name": "Justification",
            "description": "Written justification.",
            "guidelines": ["Look for tradeoffs"],
        },
    ]
    metadata_snapshot = {
        "correct_option_ids": ["opt-b"],
        "reviewer_instructions": "Focus on architectural reasoning.",
        "internal_calibration_key": "top-secret-key",
    }

    _, _, te = _create_run_with_task_eval(
        db,
        candidate=candidate,
        definition=defn,
        task=task,
        evaluation_mode=EvaluationMode.RUBRIC_SEMI_AUTOMATED,
        assignment_status=ReviewAssignmentStatus.IN_REVIEW,
        assigned_reviewer_id=reviewer1.id,
        task_payload_snapshot=task.payload,
        rubric_criteria_snapshot=criteria_snapshot,
        rubric_metadata_snapshot=metadata_snapshot,
        submission_payload_snapshot={"selected_option_ids": ["opt-b"]},
    )

    # Add one finalized automated CriterionEvaluation and one non-final/unclassified one
    ce_final_auto = CriterionEvaluation(
        task_evaluation_id=te.id,
        criterion_id="crit-auto",
        determination=CriterionDetermination.MET,
        rationale="Selected the correct option.",
        observed_facts={
            "attempted": True,
            "selected_count": 1,
            "correct_option_ids": ["opt-b"],  # must be sanitized out!
        },
        is_final=True,
    )
    ce_non_final = CriterionEvaluation(
        task_evaluation_id=te.id,
        criterion_id="crit-manual",
        determination=CriterionDetermination.INCONCLUSIVE,
        rationale="Should never appear in automated_results.",
        observed_facts={},
        is_final=False,
    )
    db.add_all([ce_final_auto, ce_non_final])

    # Add reviewer1's submitted review + draft, AND reviewer2's draft + submitted review
    rev1_submitted = ManualReview(
        task_evaluation_id=te.id,
        reviewer_id=reviewer1.id,
        revision=1,
        status=ManualReviewStatus.SUBMITTED,
        candidate_feedback="Rev1 submitted feedback",
        internal_notes="Rev1 private submitted note",
        submitted_at=datetime.now(UTC),
    )
    rev1_draft = ManualReview(
        task_evaluation_id=te.id,
        reviewer_id=reviewer1.id,
        revision=2,
        status=ManualReviewStatus.DRAFT,
        candidate_feedback="Rev1 draft feedback",
        internal_notes="Rev1 private draft note",
    )
    rev2_submitted = ManualReview(
        task_evaluation_id=te.id,
        reviewer_id=reviewer2.id,
        revision=1,
        status=ManualReviewStatus.SUBMITTED,
        candidate_feedback="Rev2 submitted feedback",
        internal_notes="REV2_SECRET_SUBMITTED_NOTE",
        submitted_at=datetime.now(UTC),
    )
    rev2_draft = ManualReview(
        task_evaluation_id=te.id,
        reviewer_id=reviewer2.id,
        revision=2,
        status=ManualReviewStatus.DRAFT,
        candidate_feedback="Rev2 draft feedback",
        internal_notes="REV2_SECRET_DRAFT_NOTE",
    )
    db.add_all([rev1_submitted, rev1_draft, rev2_submitted, rev2_draft])
    db.flush()
    db.add(
        ManualCriterionReview(
            manual_review_id=rev2_draft.id,
            criterion_id="crit-manual",
            determination=CriterionDetermination.MET,
            reviewer_comments="REV2_SECRET_CRITERION_COMMENT",
        )
    )
    db.commit()

    # Reviewer 1 fetches workspace
    res = client.get(f"/api/v1/reviews/tasks/{te.id}", headers=rev1_headers)
    assert res.status_code == status.HTTP_200_OK
    body = res.json()

    assert body["task_evaluation_id"] == str(te.id)
    assert body["task_prompt"] == task.prompt
    assert body["is_assigned_to_me"] is True
    assert body["reviewer_instructions"] == "Focus on architectural reasoning."
    assert body["submission_payload"] == {"selected_option_ids": ["opt-b"]}
    assert "secret_authoring_field" not in body["task_payload"]

    # Raw rubric metadata, answer keys, and candidate PII must never appear
    raw_text = res.text
    assert "top-secret-key" not in raw_text
    assert "correct_option_ids" not in raw_text
    assert "drop-me" not in raw_text
    assert str(candidate.id) not in raw_text
    assert "wcand_pii@nextround.in" not in raw_text

    # Semi-automated read-only automated criterion results
    assert len(body["automated_results"]) == 1
    auto_res = body["automated_results"][0]
    assert auto_res["criterion_id"] == "crit-auto"
    assert auto_res["determination"] == "MET"
    assert auto_res["observed_facts"] == {"attempted": True, "selected_count": 1}

    # Reviewer 1 sees ONLY their own draft and submitted history
    assert body["active_draft"]["id"] == str(rev1_draft.id)
    assert body["active_draft"]["internal_notes"] == "Rev1 private draft note"
    assert [r["id"] for r in body["submitted_reviews"]] == [str(rev1_submitted.id)]

    # Reviewer 2's ID, draft, internal notes, and criterion comments are completely absent
    assert str(reviewer2.id) not in raw_text
    assert "REV2_SECRET_DRAFT_NOTE" not in raw_text
    assert "REV2_SECRET_SUBMITTED_NOTE" not in raw_text
    assert "REV2_SECRET_CRITERION_COMMENT" not in raw_text

    # Admin can access workspace, sees is_assigned_to_me=False and no other reviewer's notes
    admin_res = client.get(f"/api/v1/reviews/tasks/{te.id}", headers=admin_headers)
    assert admin_res.status_code == status.HTTP_200_OK
    admin_body = admin_res.json()
    assert admin_body["is_assigned_to_me"] is False
    assert admin_body["active_draft"] is None
    assert admin_body["submitted_reviews"] == []
    assert str(reviewer1.id) not in admin_res.text
    assert str(reviewer2.id) not in admin_res.text
    assert str(admin_user.id) not in admin_res.text

    # Reviewer 2 sees only their own draft/submitted history
    rev2_res = client.get(f"/api/v1/reviews/tasks/{te.id}", headers=rev2_headers)
    assert rev2_res.status_code == status.HTTP_200_OK
    rev2_body = rev2_res.json()
    assert rev2_body["is_assigned_to_me"] is False
    assert rev2_body["active_draft"]["id"] == str(rev2_draft.id)
    assert [r["id"] for r in rev2_body["submitted_reviews"]] == [str(rev2_submitted.id)]
    assert "Rev1 private" not in rev2_res.text


def test_workspace_returns_404_for_inaccessible_or_superseded_records(
    client: TestClient, db: Session
) -> None:
    _, rev_headers = _create_user(db, email="rev404@nextround.in", role="reviewer")
    cand, _ = _create_user(db, email="cand404@nextround.in", role="user")
    defn, task = _create_definition_and_task(db)

    # 1. Nonexistent ID -> 404
    assert (
        client.get(
            f"/api/v1/reviews/tasks/{uuid.uuid4()}", headers=rev_headers
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )

    # 2. Completed / automated task -> 404
    _, _, te_done = _create_run_with_task_eval(
        db,
        candidate=cand,
        definition=defn,
        task=task,
        attempt_status=AttemptStatus.EVALUATED,
        run_status=EvaluationRunStatus.COMPLETED,
        evaluation_mode=EvaluationMode.AUTOMATED,
        is_manual_complete=True,
    )

    # 3. Superseded run -> 404
    cand2, _ = _create_user(db, email="cand404_2@nextround.in", role="user")
    attempt_sup, _, te_sup = _create_run_with_task_eval(
        db,
        candidate=cand2,
        definition=defn,
        task=task,
        run_number=1,
        run_status=EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
    )
    _create_run_with_task_eval(
        db,
        candidate=cand2,
        definition=defn,
        task=task,
        attempt=attempt_sup,
        attempt_status=AttemptStatus.EVALUATED,
        run_number=2,
        run_status=EvaluationRunStatus.COMPLETED,
        evaluation_mode=EvaluationMode.AUTOMATED,
        is_manual_complete=True,
    )
    db.commit()

    assert (
        client.get(
            f"/api/v1/reviews/tasks/{te_done.id}", headers=rev_headers
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )
    assert (
        client.get(
            f"/api/v1/reviews/tasks/{te_sup.id}", headers=rev_headers
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )
