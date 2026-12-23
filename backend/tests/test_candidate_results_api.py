import uuid
from datetime import UTC, datetime, timedelta

from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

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
from app.models.task_submission import TaskSubmission, TaskSubmissionStatus
from app.models.user import User

# ==============================================================================
# Test Fixtures & Helpers
# ==============================================================================


def register_user(
    client: TestClient, email: str, name: str = "Test Candidate"
) -> tuple[str, dict[str, str], uuid.UUID]:
    """Registers and logs in a test candidate, returning token, headers, and user id."""
    user_data = {
        "email": email,
        "password": "Password123!",
        "name": name,
    }
    reg_res = client.post("/api/v1/auth/register", json=user_data)
    assert reg_res.status_code == status.HTTP_201_CREATED, reg_res.text
    user_id = uuid.UUID(reg_res.json()["id"])

    login_data = {"username": email, "password": "Password123!"}
    res = client.post("/api/v1/auth/login", data=login_data)
    assert res.status_code == status.HTTP_200_OK, res.text
    token = res.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    return token, headers, user_id


def create_test_assessment(
    db: Session,
) -> tuple[AssessmentDefinition, AssessmentTask, AssessmentTask]:
    """Creates a published assessment definition with 1 MCQ task and 1 free-response manual task."""
    uid = uuid.uuid4().hex[:6]
    definition = AssessmentDefinition(
        identifier=f"assess-{uid}",
        version=1,
        title="Candidate Results Test Assessment",
        description="Comprehensive evaluation test assessment.",
        assessment_type=AssessmentType.CONCEPTUAL_KNOWLEDGE,
        difficulty=AssessmentDifficulty.BEGINNER,
        status=AssessmentStatus.PUBLISHED,
        duration_minutes=30,
    )
    db.add(definition)
    db.flush()

    # Task 1: Automated MCQ
    task1 = AssessmentTask(
        assessment_definition_id=definition.id,
        identifier="task-mcq-automated",
        order_index=0,
        title="MCQ Question 1",
        task_type=TaskType.MULTIPLE_CHOICE,
        prompt="Select the correct option.",
        payload={
            "choices": [
                {"id": "opt-a", "text": "Option A"},
                {"id": "opt-b", "text": "Option B"},
            ],
            "multi_select": False,
            "internal_secret": "do-not-leak-this-key",
        },
        task_metadata={"estimated_time_minutes": 5},
    )
    db.add(task1)
    db.flush()

    rubric1 = EvaluationRubric(
        task_id=task1.id,
        evaluation_mode=EvaluationMode.AUTOMATED,
        criteria=[
            {
                "criterion_id": "crit-mcq-1",
                "name": "MCQ Accuracy",
                "description": "Evaluates selection of the correct option.",
                "eval_type": "CONFORMANCE",
            }
        ],
        rubric_metadata={
            "correct_option_ids": ["opt-a"],
            "private_solution_note": "Confidential answer key",
        },
    )
    db.add(rubric1)
    db.flush()

    # Task 2: Manual Review Task
    task2 = AssessmentTask(
        assessment_definition_id=definition.id,
        identifier="task-free-response-manual",
        order_index=1,
        title="Architecture Design Problem",
        task_type=TaskType.FREE_RESPONSE,
        prompt="Design a fault-tolerant caching architecture.",
        payload={
            "format": "text",
            "deliverables": ["System design description"],
        },
        task_metadata={"estimated_time_minutes": 25},
    )
    db.add(task2)
    db.flush()

    rubric2 = EvaluationRubric(
        task_id=task2.id,
        evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
        criteria=[
            {
                "criterion_id": "crit-design-1",
                "name": "Fault Tolerance",
                "description": "Evaluates cache failover handling.",
                "eval_type": "QUALITATIVE",
            }
        ],
        rubric_metadata={
            "internal_reviewer_guidelines": "Confidential grading instructions"
        },
    )
    db.add(rubric2)
    db.commit()

    return definition, task1, task2


# ==============================================================================
# 1. Candidate Ownership & Cross-User Isolation (404 Not Found)
# ==============================================================================


def test_results_cross_candidate_isolation(client: TestClient, db: Session) -> None:
    """A candidate cannot view another candidate's evaluation results; returns 404."""
    _, headers_a, user_a_id = register_user(client, "candidate_a@nextround.in")
    _, headers_b, _ = register_user(client, "candidate_b@nextround.in")

    definition, task1, _ = create_test_assessment(db)

    # Candidate A creates attempt and submits
    attempt_a = AssessmentAttempt(
        user_id=user_a_id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.EVALUATED,
        attempt_number=1,
        started_at=datetime.now(UTC) - timedelta(minutes=10),
        submitted_at=datetime.now(UTC) - timedelta(minutes=5),
    )
    db.add(attempt_a)
    db.commit()

    # Candidate B tries to access Candidate A's /results -> 404
    res_summary = client.get(
        f"/api/v1/assessments/attempts/{attempt_a.id}/results",
        headers=headers_b,
    )
    assert res_summary.status_code == status.HTTP_404_NOT_FOUND
    assert f"Assessment attempt '{attempt_a.id}' was not found." in res_summary.text

    # Candidate B tries to access Candidate A's /results/tasks -> 404
    res_tasks = client.get(
        f"/api/v1/assessments/attempts/{attempt_a.id}/results/tasks",
        headers=headers_b,
    )
    assert res_tasks.status_code == status.HTTP_404_NOT_FOUND

    # Candidate B tries to access Candidate A's /results/tasks/{task_id} -> 404
    res_single_task = client.get(
        f"/api/v1/assessments/attempts/{attempt_a.id}/results/tasks/{task1.id}",
        headers=headers_b,
    )
    assert res_single_task.status_code == status.HTTP_404_NOT_FOUND


def test_results_unauthenticated_rejected(client: TestClient) -> None:
    """Unauthenticated requests to results endpoints are rejected with 401."""
    random_id = uuid.uuid4()
    res = client.get(f"/api/v1/assessments/attempts/{random_id}/results")
    assert res.status_code == status.HTTP_401_UNAUTHORIZED

    res2 = client.get(f"/api/v1/assessments/attempts/{random_id}/results/tasks")
    assert res2.status_code == status.HTTP_401_UNAUTHORIZED


# ==============================================================================
# 2. State Gating: Unsubmitted, Pending, Running, and Cancelled
# ==============================================================================


def test_results_unsubmitted_attempt_conflict(client: TestClient, db: Session) -> None:
    """Attempt in INITIALIZED or IN_PROGRESS returns 409 Conflict when querying results."""
    _, headers, user_id = register_user(client, "unsubmitted@nextround.in")
    definition, task1, _ = create_test_assessment(db)

    # Initialized attempt
    attempt = AssessmentAttempt(
        user_id=user_id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.INITIALIZED,
        attempt_number=1,
    )
    db.add(attempt)
    db.commit()

    res = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results", headers=headers
    )
    assert res.status_code == status.HTTP_409_CONFLICT
    assert "has not been submitted for evaluation" in res.text

    res_tasks = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results/tasks", headers=headers
    )
    assert res_tasks.status_code == status.HTTP_409_CONFLICT

    res_single = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results/tasks/{task1.id}",
        headers=headers,
    )
    assert res_single.status_code == status.HTTP_409_CONFLICT


def test_results_pending_and_running_withholds_task_outcomes(
    client: TestClient, db: Session
) -> None:
    """When EvaluationRun is PENDING or RUNNING, summary shows progress and tasks array is empty."""
    _, headers, user_id = register_user(client, "running_candidate@nextround.in")
    definition, task1, _ = create_test_assessment(db)

    attempt = AssessmentAttempt(
        user_id=user_id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.EVALUATING,
        attempt_number=1,
        started_at=datetime.now(UTC) - timedelta(minutes=5),
        submitted_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    db.add(attempt)
    db.flush()

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.RUNNING,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="hash_r",
        submission_snapshot_hash="hash_s",
        lease_token=uuid.uuid4(),
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=5),
        worker_id="test_worker_1",
    )
    db.add(run)
    db.commit()

    # Query summary
    res_summary = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results", headers=headers
    )
    assert res_summary.status_code == status.HTTP_200_OK
    data = res_summary.json()
    assert data["evaluation_status"] == "RUNNING"
    assert data["is_final"] is False
    assert data["evaluated_tasks"] == 0
    assert data["total_tasks"] == 2
    assert data["determinations_summary"] == {}

    # Query tasks: withheld during active run
    res_tasks = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results/tasks", headers=headers
    )
    assert res_tasks.status_code == status.HTTP_200_OK
    tasks_data = res_tasks.json()
    assert tasks_data["summary"]["is_final"] is False
    assert tasks_data["tasks"] == []

    # Query single task
    res_task = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results/tasks/{task1.id}",
        headers=headers,
    )
    assert res_task.status_code == status.HTTP_200_OK
    single_data = res_task.json()
    assert single_data["is_final"] is False
    assert single_data["criteria"] == []
    assert single_data["summary"] == "Evaluation in progress."


# ==============================================================================
# 3. FAILED Run Handling: No Leaks & No Substitution
# ==============================================================================


def test_results_failed_run_no_partial_results_or_error_leakage(
    client: TestClient, db: Session
) -> None:
    """
    Failed runs report FAILED without leaking stack traces or partial results,
    and do not substitute older results.
    """
    _, headers, user_id = register_user(client, "failed_eval@nextround.in")
    definition, task1, _ = create_test_assessment(db)

    attempt = AssessmentAttempt(
        user_id=user_id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.SUBMITTED,
        attempt_number=1,
        started_at=datetime.now(UTC) - timedelta(minutes=10),
        submitted_at=datetime.now(UTC) - timedelta(minutes=8),
    )
    db.add(attempt)
    db.flush()

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.FAILED,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="hash_r",
        submission_snapshot_hash="hash_s",
        error_message="Internal DB crash at /var/lib/postgresql: connection refused",
        error_details={"stack_trace": "Traceback (most recent call last)..."},
    )
    db.add(run)
    db.commit()

    # Query summary
    res_summary = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results", headers=headers
    )
    assert res_summary.status_code == status.HTTP_200_OK
    data = res_summary.json()
    assert data["evaluation_status"] == "FAILED"
    assert data["is_final"] is False
    assert data["evaluated_tasks"] == 0
    # Crucial security: error_message must NEVER appear
    assert "error_message" not in data
    assert "stack_trace" not in str(data)
    assert "Internal DB crash" not in str(data)

    # Query tasks: must be empty
    res_tasks = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results/tasks", headers=headers
    )
    assert res_tasks.status_code == status.HTTP_200_OK
    assert res_tasks.json()["tasks"] == []


# ==============================================================================
# 4. COMPLETED Evaluation Run (Full Finalized Results) & Anti-Leakage
# ==============================================================================


def test_results_completed_run_full_outcomes_and_anti_leakage(
    client: TestClient, db: Session
) -> None:
    """
    Finalized evaluation exposes qualitative criteria determinations and sanitized
    task payloads. Answer keys, rubric metadata, and worker internals are strictly absent.
    """
    _, headers, user_id = register_user(client, "completed_eval@nextround.in")
    definition, task1, task2 = create_test_assessment(db)

    now = datetime.now(UTC)
    attempt = AssessmentAttempt(
        user_id=user_id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.EVALUATED,
        attempt_number=1,
        started_at=now - timedelta(minutes=15),
        submitted_at=now - timedelta(minutes=5),
    )
    db.add(attempt)
    db.flush()

    # Create submission records for composite foreign keys
    sub1 = TaskSubmission(
        attempt_id=attempt.id,
        task_id=task1.id,
        assessment_definition_id=definition.id,
        status=TaskSubmissionStatus.COMPLETED,
        submission_payload={"selected_option_ids": ["opt-a"]},
        revision=1,
    )
    sub2 = TaskSubmission(
        attempt_id=attempt.id,
        task_id=task2.id,
        assessment_definition_id=definition.id,
        status=TaskSubmissionStatus.COMPLETED,
        submission_payload={"answer": "We use Redis with Sentinel failover."},
        revision=1,
    )
    db.add_all([sub1, sub2])
    db.flush()

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.COMPLETED,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="hash_r",
        submission_snapshot_hash="hash_s",
        lease_token=uuid.uuid4(),
        worker_id="worker_999",
        completed_at=now - timedelta(minutes=1),
    )
    db.add(run)
    db.flush()

    # Task 1 Evaluation (Automated MCQ)
    te1 = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task1.id,
        assessment_definition_id=definition.id,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.AUTOMATED,
        is_automated_complete=True,
        is_manual_complete=True,
        task_payload_snapshot=task1.payload,
        rubric_criteria_snapshot=[
            {
                "criterion_id": "crit-mcq-1",
                "name": "MCQ Accuracy",
                "description": "Evaluates selection of the correct option.",
            }
        ],
        rubric_metadata_snapshot={
            "correct_option_ids": ["opt-a"],
            "secret_author_key": "confidential_benchmark_123",
        },
        submission_payload_snapshot=sub1.submission_payload,
        evaluator_version="v1.0.0",
        summary="Automated evaluation complete.",
    )
    db.add(te1)
    db.flush()

    ce1 = CriterionEvaluation(
        task_evaluation_id=te1.id,
        criterion_id="crit-mcq-1",
        determination=CriterionDetermination.MET,
        rationale="Selected the correct option.",
        observed_facts={
            "attempted": True,
            "selected_count": 1,
            "is_correct": True,
            "private_debug_info": "Should be filtered out",
        },
        is_final=True,
    )
    db.add(ce1)

    # Task 2 Evaluation (Finalized Manual Review)
    te2 = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task2.id,
        assessment_definition_id=definition.id,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
        is_automated_complete=True,
        is_manual_complete=True,
        task_payload_snapshot=task2.payload,
        rubric_criteria_snapshot=[
            {
                "criterion_id": "crit-design-1",
                "name": "Fault Tolerance",
                "description": "Evaluates cache failover handling.",
            }
        ],
        rubric_metadata_snapshot={"private_rubric_note": "Confidential grading notes"},
        submission_payload_snapshot=sub2.submission_payload,
        evaluator_version="v1.0.0",
        summary="Manual review completed by engineering reviewer.",
    )
    db.add(te2)
    db.flush()

    ce2 = CriterionEvaluation(
        task_evaluation_id=te2.id,
        criterion_id="crit-design-1",
        determination=CriterionDetermination.MET,
        rationale="Clear Sentinel failover strategy articulated.",
        observed_facts={"attempted": True},
        is_final=True,
    )
    db.add(ce2)

    # Manual Review record
    reviewer = User(
        email="senior_reviewer@nextround.in",
        name="Senior Staff Reviewer",
        hashed_password="hashed_pwd",
        username=f"reviewer_{uuid.uuid4().hex[:6]}",
    )
    db.add(reviewer)
    db.flush()

    mr = ManualReview(
        task_evaluation_id=te2.id,
        reviewer_id=reviewer.id,
        revision=1,
        status=ManualReviewStatus.SUBMITTED,
        candidate_feedback="Well-reasoned architecture with appropriate quorum configuration.",
        internal_notes="Reviewer internal notes: candidate is strong L5 caliber.",
        submitted_at=now - timedelta(minutes=2),
    )
    db.add(mr)
    db.flush()

    mcr2 = ManualCriterionReview(
        manual_review_id=mr.id,
        criterion_id="crit-design-1",
        determination=CriterionDetermination.MET,
        reviewer_comments="Clear Sentinel failover strategy articulated.",
    )
    db.add(mcr2)
    db.commit()

    # 1. Verify Attempt Evaluation Summary
    res_summary = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results", headers=headers
    )
    assert res_summary.status_code == status.HTTP_200_OK
    sum_data = res_summary.json()
    assert sum_data["attempt_status"] == "EVALUATED"
    assert sum_data["evaluation_status"] == "COMPLETED"
    assert sum_data["is_final"] is True
    assert sum_data["total_tasks"] == 2
    assert sum_data["evaluated_tasks"] == 2
    assert sum_data["determinations_summary"] == {"MET": 2}
    assert sum_data["evaluated_at"] is not None

    # 2. Verify Full Tasks Detail
    res_tasks = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results/tasks", headers=headers
    )
    assert res_tasks.status_code == status.HTTP_200_OK
    detail_data = res_tasks.json()
    assert len(detail_data["tasks"]) == 2

    # Verify Task 1 (MCQ)
    t1_data = next(t for t in detail_data["tasks"] if t["task_id"] == str(task1.id))
    assert t1_data["is_final"] is True
    assert len(t1_data["criteria"]) == 1
    assert t1_data["criteria"][0]["determination"] == "MET"
    assert t1_data["criteria"][0]["name"] == "MCQ Accuracy"
    assert (
        t1_data["criteria"][0]["observed_facts"].get("private_debug_info") is None
    )  # Allowlist pruned

    # Verify Task 2 (Manual Review)
    t2_data = next(t for t in detail_data["tasks"] if t["task_id"] == str(task2.id))
    assert t2_data["is_final"] is True
    assert (
        t2_data["candidate_feedback"]
        == "Well-reasoned architecture with appropriate quorum configuration."
    )

    # 3. ANTI-LEAKAGE VERIFICATION ACROSS ENTIRE JSON RESPONSE
    json_text = res_tasks.text
    # Leak checks: Answer keys, solution notes
    assert "confidential_benchmark_123" not in json_text
    assert "Confidential answer key" not in json_text
    assert "Confidential grading notes" not in json_text
    assert "internal_secret" not in json_text
    assert "do-not-leak-this-key" not in json_text
    # Leak checks: Reviewer identity and internal notes
    assert str(reviewer.id) not in json_text
    assert "Senior Staff Reviewer" not in json_text
    assert "senior_reviewer@nextround.in" not in json_text
    assert "candidate is strong L5 caliber" not in json_text
    assert "internal_notes" not in json_text
    # Leak checks: Worker/queue mechanics
    assert "worker_999" not in json_text
    assert "lease_token" not in json_text


# ==============================================================================
# 5. AWAITING_MANUAL_REVIEW: Gating & Draft Anonymity
# ==============================================================================


def test_results_awaiting_manual_review_exposes_automated_hides_drafts(
    client: TestClient, db: Session
) -> None:
    """
    During AWAITING_MANUAL_REVIEW, automated task results are visible,
    while pending manual review tasks have criteria withheld and draft reviews suppressed.
    """
    _, headers, user_id = register_user(client, "awaiting_review@nextround.in")
    definition, task1, task2 = create_test_assessment(db)

    now = datetime.now(UTC)
    attempt = AssessmentAttempt(
        user_id=user_id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.MANUAL_REVIEW_PENDING,
        attempt_number=1,
        started_at=now - timedelta(minutes=20),
        submitted_at=now - timedelta(minutes=10),
    )
    db.add(attempt)
    db.flush()

    sub1 = TaskSubmission(
        attempt_id=attempt.id,
        task_id=task1.id,
        assessment_definition_id=definition.id,
        status=TaskSubmissionStatus.COMPLETED,
        submission_payload={"selected_option_ids": ["opt-a"]},
        revision=1,
    )
    sub2 = TaskSubmission(
        attempt_id=attempt.id,
        task_id=task2.id,
        assessment_definition_id=definition.id,
        status=TaskSubmissionStatus.COMPLETED,
        submission_payload={"answer": "My cache design"},
        revision=1,
    )
    db.add_all([sub1, sub2])
    db.flush()

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="hash_r",
        submission_snapshot_hash="hash_s",
    )
    db.add(run)
    db.flush()

    # Task 1: Complete automated MCQ
    te1 = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task1.id,
        assessment_definition_id=definition.id,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.AUTOMATED,
        is_automated_complete=True,
        is_manual_complete=True,
        task_payload_snapshot=task1.payload,
        rubric_criteria_snapshot=[
            {
                "criterion_id": "crit-mcq-1",
                "name": "MCQ Accuracy",
                "description": "Evaluates selection of the correct option.",
            }
        ],
        rubric_metadata_snapshot={"correct_option_ids": ["opt-a"]},
        submission_payload_snapshot=sub1.submission_payload,
        evaluator_version="v1.0.0",
        summary="MCQ evaluated.",
    )
    db.add(te1)
    db.flush()

    ce1 = CriterionEvaluation(
        task_evaluation_id=te1.id,
        criterion_id="crit-mcq-1",
        determination=CriterionDetermination.MET,
        rationale="Selected correct option.",
        observed_facts={"attempted": True},
        is_final=True,
    )
    db.add(ce1)

    # Task 2: Incomplete Manual Review
    reviewer = User(
        email="draft_reviewer@nextround.in",
        name="Draft Reviewer",
        hashed_password="hashed_pwd",
        username=f"reviewer_{uuid.uuid4().hex[:6]}",
    )
    db.add(reviewer)
    db.flush()

    te2 = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task2.id,
        assessment_definition_id=definition.id,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
        is_automated_complete=True,
        is_manual_complete=False,  # Still pending review!
        assigned_reviewer_id=reviewer.id,
        assignment_status=ReviewAssignmentStatus.IN_REVIEW,
        task_payload_snapshot=task2.payload,
        rubric_criteria_snapshot=[
            {
                "criterion_id": "crit-design-1",
                "name": "Fault Tolerance",
                "description": "Evaluates cache failover handling.",
            }
        ],
        rubric_metadata_snapshot={},
        submission_payload_snapshot=sub2.submission_payload,
        evaluator_version="v1.0.0",
        summary="Pending reviewer evaluation.",
    )
    db.add(te2)
    db.flush()

    # Draft review that must NEVER leak
    mr_draft = ManualReview(
        task_evaluation_id=te2.id,
        reviewer_id=reviewer.id,
        revision=1,
        status=ManualReviewStatus.DRAFT,
        candidate_feedback="Draft feedback: might give full marks.",
        internal_notes="Draft internal notes: check with lead first.",
    )
    db.add(mr_draft)
    db.commit()

    # Query summary
    res_summary = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results", headers=headers
    )
    assert res_summary.status_code == status.HTTP_200_OK
    sum_data = res_summary.json()
    assert sum_data["evaluation_status"] == "AWAITING_MANUAL_REVIEW"
    assert sum_data["is_final"] is False
    assert sum_data["evaluated_tasks"] == 1  # Only automated task is complete
    assert sum_data["total_tasks"] == 2
    assert sum_data["determinations_summary"] == {"MET": 1}

    # Query tasks
    res_tasks = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results/tasks", headers=headers
    )
    assert res_tasks.status_code == status.HTTP_200_OK
    tasks_data = res_tasks.json()["tasks"]
    assert len(tasks_data) == 2

    # Task 1: Complete automated
    t1 = next(t for t in tasks_data if t["task_id"] == str(task1.id))
    assert t1["is_final"] is True
    assert len(t1["criteria"]) == 1

    # Task 2: Pending manual review
    t2 = next(t for t in tasks_data if t["task_id"] == str(task2.id))
    assert t2["is_final"] is False
    assert t2["criteria"] == []
    assert t2["summary"] == "Pending manual review."
    assert t2["candidate_feedback"] is None

    # Anti-leakage: draft notes must NOT appear
    json_text = res_tasks.text
    assert "Draft feedback: might give full marks." not in json_text
    assert "Draft internal notes" not in json_text
    assert "Draft Reviewer" not in json_text
    assert str(reviewer.id) not in json_text


# ==============================================================================
# 6. Task Not Found in Attempt
# ==============================================================================


def test_results_task_not_found(client: TestClient, db: Session) -> None:
    """Querying a task ID that does not belong to the attempt returns 404."""
    _, headers, user_id = register_user(client, "task_404@nextround.in")
    definition, _, _ = create_test_assessment(db)

    attempt = AssessmentAttempt(
        user_id=user_id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.SUBMITTED,
        attempt_number=1,
        started_at=datetime.now(UTC),
        submitted_at=datetime.now(UTC),
    )
    db.add(attempt)
    db.commit()

    fake_task_id = uuid.uuid4()
    res = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results/tasks/{fake_task_id}",
        headers=headers,
    )
    assert res.status_code == status.HTTP_404_NOT_FOUND
    assert "does not belong to assessment attempt" in res.text


# ==============================================================================
# 7. No Fallback to Older Runs & Single-Task Gating
# ==============================================================================


def test_results_no_fallback_to_older_successful_run(
    client: TestClient, db: Session
) -> None:
    """
    If Run 1 was COMPLETED but Run 2 was executed and FAILED,
    the API reports Run 2 (FAILED) without falling back to Run 1.
    """
    _, headers, user_id = register_user(client, "no_fallback@nextround.in")
    definition, task1, _ = create_test_assessment(db)

    now = datetime.now(UTC)
    attempt = AssessmentAttempt(
        user_id=user_id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.SUBMITTED,
        attempt_number=1,
        started_at=now - timedelta(hours=2),
        submitted_at=now - timedelta(hours=1),
    )
    db.add(attempt)
    db.flush()

    # Run 1: Completed
    run1 = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.COMPLETED,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="hash_r1",
        submission_snapshot_hash="hash_s1",
        completed_at=now - timedelta(minutes=50),
    )
    db.add(run1)
    db.flush()

    # Run 2: Latest run is FAILED
    run2 = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=2,
        status=EvaluationRunStatus.FAILED,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="hash_r2",
        submission_snapshot_hash="hash_s2",
        error_message="Worker failed evaluating run 2",
    )
    db.add(run2)
    db.commit()

    # Check summary: must report Run 2 FAILED, not Run 1
    res = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results", headers=headers
    )
    assert res.status_code == status.HTTP_200_OK
    data = res.json()
    assert data["run_number"] == 2
    assert data["evaluation_status"] == "FAILED"
    assert data["is_final"] is False
    assert data["evaluated_tasks"] == 0

    # Tasks must be empty (no partial results from run 2, and no leakage of run 1)
    res_tasks = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results/tasks", headers=headers
    )
    assert res_tasks.status_code == status.HTTP_200_OK
    assert res_tasks.json()["tasks"] == []


def test_results_single_task_endpoint(client: TestClient, db: Session) -> None:
    """Tests GET /attempts/{attempt_id}/results/tasks/{task_id} individually."""
    _, headers, user_id = register_user(client, "single_task@nextround.in")
    definition, task1, task2 = create_test_assessment(db)

    now = datetime.now(UTC)
    attempt = AssessmentAttempt(
        user_id=user_id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.EVALUATED,
        attempt_number=1,
        started_at=now - timedelta(minutes=15),
        submitted_at=now - timedelta(minutes=5),
    )
    db.add(attempt)
    db.flush()

    sub1 = TaskSubmission(
        attempt_id=attempt.id,
        task_id=task1.id,
        assessment_definition_id=definition.id,
        status=TaskSubmissionStatus.COMPLETED,
        submission_payload={"selected_option_ids": ["opt-a"]},
        revision=1,
    )
    db.add(sub1)
    db.flush()

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.COMPLETED,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="hash_r",
        submission_snapshot_hash="hash_s",
        completed_at=now,
    )
    db.add(run)
    db.flush()

    te1 = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task1.id,
        assessment_definition_id=definition.id,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.AUTOMATED,
        is_automated_complete=True,
        is_manual_complete=True,
        task_payload_snapshot=task1.payload,
        rubric_criteria_snapshot=[
            {
                "criterion_id": "crit-mcq-1",
                "name": "MCQ Accuracy",
                "description": "Evaluates selection of the correct option.",
            }
        ],
        rubric_metadata_snapshot={"correct_option_ids": ["opt-a"]},
        submission_payload_snapshot=sub1.submission_payload,
        evaluator_version="v1.0.0",
        summary="Automated evaluation complete.",
    )
    db.add(te1)
    db.flush()

    ce1 = CriterionEvaluation(
        task_evaluation_id=te1.id,
        criterion_id="crit-mcq-1",
        determination=CriterionDetermination.MET,
        rationale="Selected the correct option.",
        observed_facts={"attempted": True, "selected_count": 1},
        is_final=True,
    )
    db.add(ce1)
    db.commit()

    # Query single task 1
    res = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results/tasks/{task1.id}",
        headers=headers,
    )
    assert res.status_code == status.HTTP_200_OK
    task_data = res.json()
    assert task_data["task_id"] == str(task1.id)
    assert task_data["is_final"] is True
    assert len(task_data["criteria"]) == 1
    assert task_data["criteria"][0]["determination"] == "MET"
    assert task_data["criteria"][0]["name"] == "MCQ Accuracy"
    assert task_data["task_payload"]["choices"] is not None
    # Anti-leakage: private secret stripped
    assert "internal_secret" not in task_data["task_payload"]
    assert "do-not-leak-this-key" not in res.text


# ==============================================================================
# 9. Targeted Hardening Tests
# ==============================================================================


def test_results_observed_facts_strictly_excludes_answer_key_facts(
    client: TestClient, db: Session
) -> None:
    """Proves all answer-key-derived fields are strictly excluded from observed_facts."""
    _, headers, user_id = register_user(client, "facts_hardening@nextround.in")
    definition, task1, _ = create_test_assessment(db)

    now = datetime.now(UTC)
    attempt = AssessmentAttempt(
        user_id=user_id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.EVALUATED,
        attempt_number=1,
        started_at=now - timedelta(minutes=10),
        submitted_at=now - timedelta(minutes=5),
    )
    db.add(attempt)
    db.flush()

    sub1 = TaskSubmission(
        attempt_id=attempt.id,
        task_id=task1.id,
        assessment_definition_id=definition.id,
        status=TaskSubmissionStatus.COMPLETED,
        submission_payload={"selected_option_ids": ["opt-a", "opt-b"]},
        revision=1,
    )
    db.add(sub1)
    db.flush()

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.COMPLETED,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="hash_r",
        submission_snapshot_hash="hash_s",
        lease_token=uuid.uuid4(),
        worker_id="worker_999",
        completed_at=now,
    )
    db.add(run)
    db.flush()

    te1 = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task1.id,
        assessment_definition_id=definition.id,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.AUTOMATED,
        is_automated_complete=True,
        is_manual_complete=True,
        task_payload_snapshot=task1.payload,
        rubric_criteria_snapshot=[
            {"criterion_id": "crit-mcq-1", "name": "MCQ Accuracy"}
        ],
        rubric_metadata_snapshot={"correct_option_ids": ["opt-a"]},
        submission_payload_snapshot=sub1.submission_payload,
        evaluator_version="v1.0.0",
        summary="MCQ evaluated.",
    )
    db.add(te1)
    db.flush()

    ce1 = CriterionEvaluation(
        task_evaluation_id=te1.id,
        criterion_id="crit-mcq-1",
        determination=CriterionDetermination.PARTIALLY_MET,
        rationale="Partial selection made.",
        observed_facts={
            "attempted": True,
            "selected_count": 2,
            "unique_selected_count": 2,
            "is_conforming": True,
            "is_correct": False,
            "correct_count": 1,
            "incorrect_count": 1,
            "total_correct_required": 2,
            "is_all_correct": False,
            "is_partial": True,
            "answer_key": ["opt-a"],
        },
        is_final=True,
    )
    db.add(ce1)
    db.commit()

    res = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results/tasks/{task1.id}",
        headers=headers,
    )
    assert res.status_code == status.HTTP_200_OK
    data = res.json()
    facts = data["criteria"][0]["observed_facts"]

    # Allowed safe fields
    assert facts == {
        "attempted": True,
        "selected_count": 2,
        "unique_selected_count": 2,
        "is_conforming": True,
    }

    # Strict exclusions of answer-key-derived fields
    forbidden_keys = [
        "is_correct",
        "correct_count",
        "incorrect_count",
        "total_correct_required",
        "is_all_correct",
        "is_partial",
        "answer_key",
    ]
    for key in forbidden_keys:
        assert key not in facts


def test_results_filters_non_final_criterion_evaluations(
    client: TestClient, db: Session
) -> None:
    """Criteria with is_final=False are never exposed to candidates."""
    _, headers, user_id = register_user(client, "non_final_crit@nextround.in")
    definition, task1, _ = create_test_assessment(db)

    now = datetime.now(UTC)
    attempt = AssessmentAttempt(
        user_id=user_id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.EVALUATED,
        attempt_number=1,
        started_at=now - timedelta(minutes=10),
        submitted_at=now - timedelta(minutes=5),
    )
    db.add(attempt)
    db.flush()

    sub1 = TaskSubmission(
        attempt_id=attempt.id,
        task_id=task1.id,
        assessment_definition_id=definition.id,
        status=TaskSubmissionStatus.COMPLETED,
        submission_payload={"selected_option_ids": ["opt-a"]},
        revision=1,
    )
    db.add(sub1)
    db.flush()

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.COMPLETED,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="hash_r",
        submission_snapshot_hash="hash_s",
        lease_token=uuid.uuid4(),
        worker_id="worker_999",
        completed_at=now,
    )
    db.add(run)
    db.flush()

    te1 = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task1.id,
        assessment_definition_id=definition.id,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.AUTOMATED,
        is_automated_complete=True,
        is_manual_complete=True,
        task_payload_snapshot=task1.payload,
        rubric_criteria_snapshot=[
            {"criterion_id": "crit-final", "name": "Final Criterion"},
            {"criterion_id": "crit-draft", "name": "Draft Criterion"},
        ],
        rubric_metadata_snapshot={"correct_option_ids": ["opt-a"]},
        submission_payload_snapshot=sub1.submission_payload,
        evaluator_version="v1.0.0",
        summary="MCQ evaluated.",
    )
    db.add(te1)
    db.flush()

    ce_final = CriterionEvaluation(
        task_evaluation_id=te1.id,
        criterion_id="crit-final",
        determination=CriterionDetermination.MET,
        rationale="Finalized criterion rationale.",
        observed_facts={"attempted": True},
        is_final=True,
    )
    ce_draft = CriterionEvaluation(
        task_evaluation_id=te1.id,
        criterion_id="crit-draft",
        determination=CriterionDetermination.NOT_MET,
        rationale="Unfinalized intermediate determination.",
        observed_facts={"attempted": True},
        is_final=False,
    )
    db.add_all([ce_final, ce_draft])
    db.commit()

    res = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results/tasks/{task1.id}",
        headers=headers,
    )
    assert res.status_code == status.HTTP_200_OK
    data = res.json()
    assert len(data["criteria"]) == 1
    assert data["criteria"][0]["criterion_id"] == "crit-final"
    assert "crit-draft" not in res.text


def test_results_manual_task_not_final_without_submitted_review(
    client: TestClient, db: Session
) -> None:
    """Manual tasks require a SUBMITTED ManualReview before finality or feedback can be exposed."""
    _, headers, user_id = register_user(client, "manual_no_review@nextround.in")
    definition, _, task2 = create_test_assessment(db)

    now = datetime.now(UTC)
    attempt = AssessmentAttempt(
        user_id=user_id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.MANUAL_REVIEW_PENDING,
        attempt_number=1,
        started_at=now - timedelta(minutes=10),
        submitted_at=now - timedelta(minutes=5),
    )
    db.add(attempt)
    db.flush()

    sub2 = TaskSubmission(
        attempt_id=attempt.id,
        task_id=task2.id,
        assessment_definition_id=definition.id,
        status=TaskSubmissionStatus.COMPLETED,
        submission_payload={"answer": "Draft architecture text."},
        revision=1,
    )
    db.add(sub2)
    db.flush()

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="hash_r",
        submission_snapshot_hash="hash_s",
        lease_token=uuid.uuid4(),
        worker_id="worker_999",
    )
    db.add(run)
    db.flush()

    # Task marked is_manual_complete=True, but NO ManualReview exists
    te2 = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task2.id,
        assessment_definition_id=definition.id,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
        is_automated_complete=True,
        is_manual_complete=True,
        task_payload_snapshot=task2.payload,
        rubric_criteria_snapshot=[{"criterion_id": "crit-design-1"}],
        rubric_metadata_snapshot={},
        submission_payload_snapshot=sub2.submission_payload,
        evaluator_version="v1.0.0",
        summary="Awaiting manual review.",
    )
    db.add(te2)
    db.commit()

    res = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results/tasks/{task2.id}",
        headers=headers,
    )
    assert res.status_code == status.HTTP_200_OK
    data = res.json()
    assert data["is_final"] is False
    assert data["criteria"] == []
    assert data["candidate_feedback"] is None
    assert data["summary"] == "Pending manual review."


def test_results_selects_latest_submitted_review_ignoring_drafts(
    client: TestClient, db: Session
) -> None:
    """When multiple revisions exist including drafts, strictly select the latest SUBMITTED revision."""
    _, headers, user_id = register_user(client, "draft_isolation@nextround.in")
    definition, _, task2 = create_test_assessment(db)

    now = datetime.now(UTC)
    attempt = AssessmentAttempt(
        user_id=user_id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.MANUAL_REVIEW_PENDING,
        attempt_number=1,
        started_at=now - timedelta(minutes=10),
        submitted_at=now - timedelta(minutes=5),
    )
    db.add(attempt)
    db.flush()

    sub2 = TaskSubmission(
        attempt_id=attempt.id,
        task_id=task2.id,
        assessment_definition_id=definition.id,
        status=TaskSubmissionStatus.COMPLETED,
        submission_payload={"answer": "Architecture submission."},
        revision=1,
    )
    db.add(sub2)
    db.flush()

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="hash_r",
        submission_snapshot_hash="hash_s",
        lease_token=uuid.uuid4(),
        worker_id="worker_999",
    )
    db.add(run)
    db.flush()

    te2 = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task2.id,
        assessment_definition_id=definition.id,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
        is_automated_complete=True,
        is_manual_complete=True,
        task_payload_snapshot=task2.payload,
        rubric_criteria_snapshot=[
            {
                "criterion_id": "crit-design-1",
                "name": "Fault Tolerance",
            }
        ],
        rubric_metadata_snapshot={},
        submission_payload_snapshot=sub2.submission_payload,
        evaluator_version="v1.0.0",
        summary="Manual review completed.",
    )
    db.add(te2)
    db.flush()

    reviewer = User(
        email="rev_iso@nextround.in",
        name="Staff Reviewer",
        hashed_password="hashed_pwd",
        username=f"rev_{uuid.uuid4().hex[:6]}",
    )
    db.add(reviewer)
    db.flush()

    # Revision 1: SUBMITTED
    mr1 = ManualReview(
        task_evaluation_id=te2.id,
        reviewer_id=reviewer.id,
        revision=1,
        status=ManualReviewStatus.SUBMITTED,
        candidate_feedback="Finalized feedback from revision 1.",
        internal_notes="Internal notes rev 1.",
        submitted_at=now - timedelta(minutes=2),
    )
    db.add(mr1)
    db.flush()

    mcr1 = ManualCriterionReview(
        manual_review_id=mr1.id,
        criterion_id="crit-design-1",
        determination=CriterionDetermination.MET,
        reviewer_comments="Rationale rev 1.",
    )
    # Revision 2: DRAFT (must be ignored)
    mr2 = ManualReview(
        task_evaluation_id=te2.id,
        reviewer_id=reviewer.id,
        revision=2,
        status=ManualReviewStatus.DRAFT,
        candidate_feedback="UNPUBLISHED DRAFT FEEDBACK DO NOT LEAK",
        internal_notes="CONFIDENTIAL DRAFT NOTES DO NOT LEAK",
        submitted_at=None,
    )
    db.add(mr2)
    db.flush()

    mcr2 = ManualCriterionReview(
        manual_review_id=mr2.id,
        criterion_id="crit-design-1",
        determination=CriterionDetermination.NOT_MET,
        reviewer_comments="Draft comments rev 2.",
    )
    db.add_all([mcr1, mcr2])
    db.commit()

    res = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results/tasks/{task2.id}",
        headers=headers,
    )
    assert res.status_code == status.HTTP_200_OK
    data = res.json()
    assert data["is_final"] is True
    assert data["candidate_feedback"] == "Finalized feedback from revision 1."
    assert len(data["criteria"]) == 1
    assert data["criteria"][0]["determination"] == "MET"
    assert data["criteria"][0]["rationale"] == "Evaluated via manual review."

    # Strict anti-leakage of draft content and internal reviewer comments
    assert "Rationale rev 1." not in res.text
    assert "UNPUBLISHED DRAFT FEEDBACK DO NOT LEAK" not in res.text
    assert "CONFIDENTIAL DRAFT NOTES DO NOT LEAK" not in res.text
    assert "Draft comments rev 2." not in res.text


def test_results_manual_criteria_relational_persistence_association(
    client: TestClient, db: Session
) -> None:
    """Manual criteria outcomes are sourced strictly from ManualCriterionReview in the submitted revision."""
    _, headers, user_id = register_user(client, "relational_rev@nextround.in")
    definition, _, task2 = create_test_assessment(db)

    now = datetime.now(UTC)
    attempt = AssessmentAttempt(
        user_id=user_id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.MANUAL_REVIEW_PENDING,
        attempt_number=1,
        started_at=now - timedelta(minutes=10),
        submitted_at=now - timedelta(minutes=5),
    )
    db.add(attempt)
    db.flush()

    sub2 = TaskSubmission(
        attempt_id=attempt.id,
        task_id=task2.id,
        assessment_definition_id=definition.id,
        status=TaskSubmissionStatus.COMPLETED,
        submission_payload={"answer": "Design text."},
        revision=1,
    )
    db.add(sub2)
    db.flush()

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="hash_r",
        submission_snapshot_hash="hash_s",
        lease_token=uuid.uuid4(),
        worker_id="worker_999",
    )
    db.add(run)
    db.flush()

    te2 = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task2.id,
        assessment_definition_id=definition.id,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
        is_automated_complete=True,
        is_manual_complete=True,
        task_payload_snapshot=task2.payload,
        rubric_criteria_snapshot=[
            {
                "criterion_id": "crit-design-1",
                "name": "Design Scalability",
                "description": "Evaluates horizontal scaling.",
            }
        ],
        rubric_metadata_snapshot={},
        submission_payload_snapshot=sub2.submission_payload,
        evaluator_version="v1.0.0",
        summary="Review completed.",
    )
    db.add(te2)
    db.flush()

    reviewer = User(
        email="rev_rel@nextround.in",
        name="Architecture Reviewer",
        hashed_password="hashed_pwd",
        username=f"rev_{uuid.uuid4().hex[:6]}",
    )
    db.add(reviewer)
    db.flush()

    mr = ManualReview(
        task_evaluation_id=te2.id,
        reviewer_id=reviewer.id,
        revision=1,
        status=ManualReviewStatus.SUBMITTED,
        candidate_feedback="Clear scaling architecture.",
        internal_notes="Internal reviewer notes.",
        submitted_at=now - timedelta(minutes=1),
    )
    db.add(mr)
    db.flush()

    mcr = ManualCriterionReview(
        manual_review_id=mr.id,
        criterion_id="crit-design-1",
        determination=CriterionDetermination.PARTIALLY_MET,
        reviewer_comments="Partitioning strategy could be improved.",
    )
    db.add(mcr)
    db.commit()

    res = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results/tasks/{task2.id}",
        headers=headers,
    )
    assert res.status_code == status.HTTP_200_OK
    data = res.json()
    assert len(data["criteria"]) == 1
    crit = data["criteria"][0]
    assert crit["criterion_id"] == "crit-design-1"
    assert crit["name"] == "Design Scalability"
    assert crit["description"] == "Evaluates horizontal scaling."
    assert crit["determination"] == "PARTIALLY_MET"
    assert crit["rationale"] == "Evaluated via manual review."
    assert crit["observed_facts"] == {}
    assert crit["is_final"] is True
    assert "Partitioning strategy could be improved." not in res.text


def test_results_pending_or_failed_attempt_reports_attempted_participation_for_submitted_tasks(
    client: TestClient, db: Session
) -> None:
    """Tasks with candidate submissions report ATTEMPTED participation even when evaluation failed or pending."""
    _, headers, user_id = register_user(client, "participation_check@nextround.in")
    definition, task1, task2 = create_test_assessment(db)

    now = datetime.now(UTC)
    attempt = AssessmentAttempt(
        user_id=user_id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.SUBMITTED,
        attempt_number=1,
        started_at=now - timedelta(minutes=10),
        submitted_at=now - timedelta(minutes=5),
    )
    db.add(attempt)
    db.flush()

    # Candidate attempted task 1, but did not start task 2
    sub1 = TaskSubmission(
        attempt_id=attempt.id,
        task_id=task1.id,
        assessment_definition_id=definition.id,
        status=TaskSubmissionStatus.COMPLETED,
        submission_payload={"selected_option_ids": ["opt-a"]},
        revision=1,
    )
    sub2 = TaskSubmission(
        attempt_id=attempt.id,
        task_id=task2.id,
        assessment_definition_id=definition.id,
        status=TaskSubmissionStatus.NOT_STARTED,
        submission_payload={},
        revision=1,
    )
    db.add_all([sub1, sub2])
    db.flush()

    # Evaluation failed
    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.FAILED,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="hash_r",
        submission_snapshot_hash="hash_s",
        lease_token=uuid.uuid4(),
        worker_id="worker_999",
    )
    db.add(run)
    db.commit()

    # Query task 1: was attempted
    res1 = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results/tasks/{task1.id}",
        headers=headers,
    )
    assert res1.status_code == status.HTTP_200_OK
    data1 = res1.json()
    assert data1["participation_status"] == "ATTEMPTED"
    assert data1["is_final"] is False
    assert data1["criteria"] == []

    # Query task 2: not started
    res2 = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results/tasks/{task2.id}",
        headers=headers,
    )
    assert res2.status_code == status.HTTP_200_OK
    data2 = res2.json()
    assert data2["participation_status"] == "UNATTEMPTED"
    assert data2["is_final"] is False
    assert data2["criteria"] == []


def test_results_pending_manual_task_derives_mode_from_rubric(
    client: TestClient, db: Session
) -> None:
    """When task evaluation is pending or absent, evaluation_mode is derived from rubric, not hardcoded AUTOMATED."""
    _, headers, user_id = register_user(client, "mode_derivation@nextround.in")
    definition, task1, task2 = create_test_assessment(db)

    now = datetime.now(UTC)
    attempt = AssessmentAttempt(
        user_id=user_id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.EVALUATING,
        attempt_number=1,
        started_at=now - timedelta(minutes=10),
        submitted_at=now - timedelta(minutes=5),
    )
    db.add(attempt)
    db.flush()

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.RUNNING,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="hash_r",
        submission_snapshot_hash="hash_s",
        lease_token=uuid.uuid4(),
        worker_id="worker_999",
    )
    db.add(run)
    db.commit()

    # Task 1 (rubric mode = AUTOMATED)
    res1 = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results/tasks/{task1.id}",
        headers=headers,
    )
    assert res1.status_code == status.HTTP_200_OK
    assert res1.json()["evaluation_mode"] == "AUTOMATED"

    # Task 2 (rubric mode = RUBRIC_MANUAL)
    res2 = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results/tasks/{task2.id}",
        headers=headers,
    )
    assert res2.status_code == status.HTTP_200_OK
    assert res2.json()["evaluation_mode"] == "RUBRIC_MANUAL"


def test_results_inconsistent_attempt_and_run_states_withhold_results(
    client: TestClient, db: Session
) -> None:
    """Inconsistent attempt/run lifecycle states (e.g. COMPLETED run with EVALUATING attempt) withhold results."""
    _, headers, user_id = register_user(client, "inconsistent_states@nextround.in")
    definition, task1, _ = create_test_assessment(db)

    now = datetime.now(UTC)
    # Attempt remains in EVALUATING while run claims COMPLETED (inconsistent state)
    attempt = AssessmentAttempt(
        user_id=user_id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.EVALUATING,
        attempt_number=1,
        started_at=now - timedelta(minutes=10),
        submitted_at=now - timedelta(minutes=5),
    )
    db.add(attempt)
    db.flush()

    sub1 = TaskSubmission(
        attempt_id=attempt.id,
        task_id=task1.id,
        assessment_definition_id=definition.id,
        status=TaskSubmissionStatus.COMPLETED,
        submission_payload={"selected_option_ids": ["opt-a"]},
        revision=1,
    )
    db.add(sub1)
    db.flush()

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.COMPLETED,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="hash_r",
        submission_snapshot_hash="hash_s",
        lease_token=uuid.uuid4(),
        worker_id="worker_999",
        completed_at=now,
    )
    db.add(run)
    db.flush()

    te1 = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task1.id,
        assessment_definition_id=definition.id,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.AUTOMATED,
        is_automated_complete=True,
        is_manual_complete=True,
        task_payload_snapshot=task1.payload,
        rubric_criteria_snapshot=[{"criterion_id": "crit-mcq-1"}],
        rubric_metadata_snapshot={"correct_option_ids": ["opt-a"]},
        submission_payload_snapshot=sub1.submission_payload,
        evaluator_version="v1.0.0",
        summary="MCQ evaluated.",
    )
    db.add(te1)
    db.flush()

    ce1 = CriterionEvaluation(
        task_evaluation_id=te1.id,
        criterion_id="crit-mcq-1",
        determination=CriterionDetermination.MET,
        rationale="Correct option selected.",
        observed_facts={"attempted": True},
        is_final=True,
    )
    db.add(ce1)
    db.commit()

    # Query summary: is_final must be False, evaluated_tasks must be 0
    res_summary = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results", headers=headers
    )
    assert res_summary.status_code == status.HTTP_200_OK
    sum_data = res_summary.json()
    assert sum_data["is_final"] is False
    assert sum_data["evaluated_tasks"] == 0
    assert sum_data["determinations_summary"] == {}

    # Query tasks list: must be empty
    res_tasks = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results/tasks", headers=headers
    )
    assert res_tasks.status_code == status.HTTP_200_OK
    assert res_tasks.json()["tasks"] == []

    # Query single task: must be unfinalized and withhold determinations
    res_single = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results/tasks/{task1.id}",
        headers=headers,
    )
    assert res_single.status_code == status.HTTP_200_OK
    single_data = res_single.json()
    assert single_data["is_final"] is False
    assert single_data["criteria"] == []
    assert single_data["summary"] == "Evaluation pending synchronization."


def test_results_pure_manual_submitted_review_without_criterion_rows_has_no_fallback(
    client: TestClient, db: Session
) -> None:
    """
    A RUBRIC_MANUAL task with a SUBMITTED ManualReview containing zero ManualCriterionReview rows
    exposes candidate feedback but returns an empty criteria list (never falling back to
    TaskEvaluation.criterion_evaluations).
    """
    _, headers, user_id = register_user(client, "pure_manual_no_fallback@nextround.in")
    definition, _, task2 = create_test_assessment(db)

    now = datetime.now(UTC)
    attempt = AssessmentAttempt(
        user_id=user_id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.MANUAL_REVIEW_PENDING,
        attempt_number=1,
        started_at=now - timedelta(minutes=10),
        submitted_at=now - timedelta(minutes=5),
    )
    db.add(attempt)
    db.flush()

    sub2 = TaskSubmission(
        attempt_id=attempt.id,
        task_id=task2.id,
        assessment_definition_id=definition.id,
        status=TaskSubmissionStatus.COMPLETED,
        submission_payload={"answer": "Manual architecture writeup."},
        revision=1,
    )
    db.add(sub2)
    db.flush()

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="hash_r",
        submission_snapshot_hash="hash_s",
        lease_token=uuid.uuid4(),
        worker_id="worker_999",
    )
    db.add(run)
    db.flush()

    te2 = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task2.id,
        assessment_definition_id=definition.id,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
        is_automated_complete=True,
        is_manual_complete=True,
        task_payload_snapshot=task2.payload,
        rubric_criteria_snapshot=[
            {"criterion_id": "crit-design-1", "name": "Fault Tolerance"}
        ],
        rubric_metadata_snapshot={},
        submission_payload_snapshot=sub2.submission_payload,
        evaluator_version="v1.0.0",
        summary="Manual review finalized.",
    )
    db.add(te2)
    db.flush()

    # Fallback CriterionEvaluation row that MUST NOT be exposed for RUBRIC_MANUAL
    ce_fallback = CriterionEvaluation(
        task_evaluation_id=te2.id,
        criterion_id="crit-design-1",
        determination=CriterionDetermination.MET,
        rationale="SHOULD_NOT_FALLBACK_TO_CRITERION_EVALUATION",
        observed_facts={"attempted": True},
        is_final=True,
    )
    db.add(ce_fallback)

    reviewer = User(
        email="rev_nofallback@nextround.in",
        name="Staff Reviewer",
        hashed_password="hashed_pwd",
        username=f"rev_{uuid.uuid4().hex[:6]}",
    )
    db.add(reviewer)
    db.flush()

    # Submitted ManualReview with zero ManualCriterionReview rows
    mr = ManualReview(
        task_evaluation_id=te2.id,
        reviewer_id=reviewer.id,
        revision=1,
        status=ManualReviewStatus.SUBMITTED,
        candidate_feedback="Overall strong design narrative.",
        internal_notes="Confidential note.",
        submitted_at=now - timedelta(minutes=1),
    )
    db.add(mr)
    db.commit()

    res = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results/tasks/{task2.id}",
        headers=headers,
    )
    assert res.status_code == status.HTTP_200_OK
    data = res.json()
    assert data["is_final"] is True
    assert data["candidate_feedback"] == "Overall strong design narrative."
    assert data["criteria"] == []
    assert "SHOULD_NOT_FALLBACK_TO_CRITERION_EVALUATION" not in res.text


def test_results_semi_automated_exposes_only_explicit_automated_and_latest_manual_criteria(
    client: TestClient, db: Session
) -> None:
    """
    For RUBRIC_SEMI_AUTOMATED:
    - Exposes ManualCriterionReview rows only from the latest SUBMITTED revision (excluding older submitted and DRAFT).
    - Exposes CriterionEvaluation rows only when explicitly marked automated by the rubric definition and is_final=True.
    - Withholds ambiguous CriterionEvaluation rows that lack explicit automated classification.
    """
    _, headers, user_id = register_user(client, "semi_auto_strict@nextround.in")
    definition, _, task2 = create_test_assessment(db)

    now = datetime.now(UTC)
    attempt = AssessmentAttempt(
        user_id=user_id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.EVALUATED,
        attempt_number=1,
        started_at=now - timedelta(minutes=15),
        submitted_at=now - timedelta(minutes=5),
    )
    db.add(attempt)
    db.flush()

    sub2 = TaskSubmission(
        attempt_id=attempt.id,
        task_id=task2.id,
        assessment_definition_id=definition.id,
        status=TaskSubmissionStatus.COMPLETED,
        submission_payload={"answer": "Hybrid system design."},
        revision=1,
    )
    db.add(sub2)
    db.flush()

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.COMPLETED,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="hash_r",
        submission_snapshot_hash="hash_s",
        lease_token=uuid.uuid4(),
        worker_id="worker_999",
        completed_at=now - timedelta(minutes=1),
    )
    db.add(run)
    db.flush()

    te2 = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task2.id,
        assessment_definition_id=definition.id,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.RUBRIC_SEMI_AUTOMATED,
        is_automated_complete=True,
        is_manual_complete=True,
        task_payload_snapshot=task2.payload,
        rubric_criteria_snapshot=[
            {
                "criterion_id": "crit-auto-explicit",
                "name": "Automated Format Check",
                "description": "Explicitly automated criterion.",
                "evaluation_mode": "AUTOMATED",
            },
            {
                "criterion_id": "crit-auto-nonfinal",
                "name": "Non-Final Automated Check",
                "is_automated": True,
            },
            {
                "criterion_id": "crit-ambiguous-no-mode",
                "name": "Ambiguous Criterion",
                "eval_type": "QUALITATIVE",
            },
            {
                "criterion_id": "crit-manual-1",
                "name": "Architecture Depth",
                "description": "Reviewed by human staff.",
            },
        ],
        rubric_metadata_snapshot={},
        submission_payload_snapshot=sub2.submission_payload,
        evaluator_version="v1.0.0",
        summary="Semi-automated evaluation complete.",
    )
    db.add(te2)
    db.flush()

    # Automated CriterionEvaluation rows
    ce_auto_ok = CriterionEvaluation(
        task_evaluation_id=te2.id,
        criterion_id="crit-auto-explicit",
        determination=CriterionDetermination.MET,
        rationale="Explicit automated check passed.",
        observed_facts={"attempted": True, "is_conforming": True},
        is_final=True,
    )
    ce_auto_nonfinal = CriterionEvaluation(
        task_evaluation_id=te2.id,
        criterion_id="crit-auto-nonfinal",
        determination=CriterionDetermination.NOT_MET,
        rationale="NONFINAL_SHOULD_BE_EXCLUDED",
        observed_facts={"attempted": True},
        is_final=False,
    )
    ce_ambiguous = CriterionEvaluation(
        task_evaluation_id=te2.id,
        criterion_id="crit-ambiguous-no-mode",
        determination=CriterionDetermination.NOT_MET,
        rationale="AMBIGUOUS_SHOULD_BE_WITHHELD",
        observed_facts={"attempted": True},
        is_final=True,
    )
    db.add_all([ce_auto_ok, ce_auto_nonfinal, ce_ambiguous])

    reviewer = User(
        email="rev_semiauto@nextround.in",
        name="SemiAuto Reviewer",
        hashed_password="hashed_pwd",
        username=f"rev_{uuid.uuid4().hex[:6]}",
    )
    db.add(reviewer)
    db.flush()

    # Revision 1: Older SUBMITTED (must be excluded)
    mr_old = ManualReview(
        task_evaluation_id=te2.id,
        reviewer_id=reviewer.id,
        revision=1,
        status=ManualReviewStatus.SUBMITTED,
        candidate_feedback="OLD_SUBMITTED_FEEDBACK",
        internal_notes="Old internal note.",
        submitted_at=now - timedelta(minutes=4),
    )
    # Revision 2: Latest SUBMITTED (must be selected)
    mr_latest = ManualReview(
        task_evaluation_id=te2.id,
        reviewer_id=reviewer.id,
        revision=2,
        status=ManualReviewStatus.SUBMITTED,
        candidate_feedback="Latest submitted feedback.",
        internal_notes="Latest internal note.",
        submitted_at=now - timedelta(minutes=2),
    )
    # Revision 3: DRAFT (must be excluded)
    mr_draft = ManualReview(
        task_evaluation_id=te2.id,
        reviewer_id=reviewer.id,
        revision=3,
        status=ManualReviewStatus.DRAFT,
        candidate_feedback="DRAFT_FEEDBACK_DO_NOT_LEAK",
        internal_notes="Draft internal note.",
        submitted_at=None,
    )
    db.add_all([mr_old, mr_latest, mr_draft])
    db.flush()

    mcr_old = ManualCriterionReview(
        manual_review_id=mr_old.id,
        criterion_id="crit-manual-1",
        determination=CriterionDetermination.NOT_MET,
        reviewer_comments="OLD_SUBMITTED_COMMENT",
    )
    mcr_latest = ManualCriterionReview(
        manual_review_id=mr_latest.id,
        criterion_id="crit-manual-1",
        determination=CriterionDetermination.MET,
        reviewer_comments="Latest submitted manual comment.",
    )
    mcr_draft = ManualCriterionReview(
        manual_review_id=mr_draft.id,
        criterion_id="crit-manual-1",
        determination=CriterionDetermination.INCONCLUSIVE,
        reviewer_comments="DRAFT_COMMENT_DO_NOT_LEAK",
    )
    db.add_all([mcr_old, mcr_latest, mcr_draft])
    db.commit()

    res = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results/tasks/{task2.id}",
        headers=headers,
    )
    assert res.status_code == status.HTTP_200_OK
    data = res.json()
    assert data["is_final"] is True
    assert data["candidate_feedback"] == "Latest submitted feedback."

    by_cid = {c["criterion_id"]: c for c in data["criteria"]}
    assert set(by_cid.keys()) == {"crit-manual-1", "crit-auto-explicit"}
    assert by_cid["crit-manual-1"]["determination"] == "MET"
    assert by_cid["crit-manual-1"]["rationale"] == "Evaluated via manual review."
    assert by_cid["crit-auto-explicit"]["determination"] == "MET"
    assert (
        by_cid["crit-auto-explicit"]["rationale"] == "Explicit automated check passed."
    )

    # Verify excluded content never leaks
    assert "Latest submitted manual comment." not in res.text
    assert "AMBIGUOUS_SHOULD_BE_WITHHELD" not in res.text
    assert "NONFINAL_SHOULD_BE_EXCLUDED" not in res.text
    assert "OLD_SUBMITTED_FEEDBACK" not in res.text
    assert "OLD_SUBMITTED_COMMENT" not in res.text
    assert "DRAFT_FEEDBACK_DO_NOT_LEAK" not in res.text
    assert "DRAFT_COMMENT_DO_NOT_LEAK" not in res.text


def test_results_withholds_internal_reviewer_comments_and_evaluator_summary(
    client: TestClient, db: Session
) -> None:
    """
    Proves that internal ManualCriterionReview.reviewer_comments, ManualReview.internal_notes,
    and internal TaskEvaluation.summary are never leaked to candidates, while explicit
    ManualReview.candidate_feedback remains accessible.
    """
    _, headers, user_id = register_user(client, "privacy_audit@nextround.in")
    definition, task1, task2 = create_test_assessment(db)

    now = datetime.now(UTC)
    attempt = AssessmentAttempt(
        user_id=user_id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.EVALUATED,
        attempt_number=1,
        started_at=now - timedelta(minutes=15),
        submitted_at=now - timedelta(minutes=5),
    )
    db.add(attempt)
    db.flush()

    sub1 = TaskSubmission(
        attempt_id=attempt.id,
        task_id=task1.id,
        assessment_definition_id=definition.id,
        status=TaskSubmissionStatus.COMPLETED,
        submission_payload={"selected_option_ids": ["opt-a"]},
        revision=1,
    )
    sub2 = TaskSubmission(
        attempt_id=attempt.id,
        task_id=task2.id,
        assessment_definition_id=definition.id,
        status=TaskSubmissionStatus.COMPLETED,
        submission_payload={"answer": "Detailed architecture."},
        revision=1,
    )
    db.add_all([sub1, sub2])
    db.flush()

    run = EvaluationRun(
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        status=EvaluationRunStatus.COMPLETED,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash="hash_r",
        submission_snapshot_hash="hash_s",
        lease_token=uuid.uuid4(),
        worker_id="worker_999",
        completed_at=now - timedelta(minutes=1),
    )
    db.add(run)
    db.flush()

    te1 = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task1.id,
        assessment_definition_id=definition.id,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.AUTOMATED,
        is_automated_complete=True,
        is_manual_complete=True,
        task_payload_snapshot=task1.payload,
        rubric_criteria_snapshot=[{"criterion_id": "crit-mcq-1", "name": "MCQ"}],
        rubric_metadata_snapshot={"correct_option_ids": ["opt-a"]},
        submission_payload_snapshot=sub1.submission_payload,
        evaluator_version="v1.0.0",
        summary="INTERNAL_AUTO_SUMMARY_SHOULD_NOT_LEAK",
    )
    te2 = TaskEvaluation(
        evaluation_run_id=run.id,
        attempt_id=attempt.id,
        task_id=task2.id,
        assessment_definition_id=definition.id,
        participation_status=ParticipationStatus.ATTEMPTED,
        evaluation_mode=EvaluationMode.RUBRIC_MANUAL,
        is_automated_complete=True,
        is_manual_complete=True,
        task_payload_snapshot=task2.payload,
        rubric_criteria_snapshot=[{"criterion_id": "crit-design-1", "name": "Design"}],
        rubric_metadata_snapshot={},
        submission_payload_snapshot=sub2.submission_payload,
        evaluator_version="v1.0.0",
        summary="INTERNAL_MANUAL_SUMMARY_SHOULD_NOT_LEAK",
    )
    db.add_all([te1, te2])
    db.flush()

    ce1 = CriterionEvaluation(
        task_evaluation_id=te1.id,
        criterion_id="crit-mcq-1",
        determination=CriterionDetermination.MET,
        rationale="Selected the correct option.",
        observed_facts={"attempted": True},
        is_final=True,
    )
    db.add(ce1)

    reviewer = User(
        email="rev_privacy@nextround.in",
        name="Privacy Reviewer",
        hashed_password="hashed_pwd",
        username=f"rev_{uuid.uuid4().hex[:6]}",
    )
    db.add(reviewer)
    db.flush()

    mr = ManualReview(
        task_evaluation_id=te2.id,
        reviewer_id=reviewer.id,
        revision=1,
        status=ManualReviewStatus.SUBMITTED,
        candidate_feedback="Explicit candidate-facing feedback: strong failover design.",
        internal_notes="PRIVATE_REVIEWER_INTERNAL_NOTES_DO_NOT_LEAK",
        submitted_at=now - timedelta(minutes=2),
    )
    db.add(mr)
    db.flush()

    mcr = ManualCriterionReview(
        manual_review_id=mr.id,
        criterion_id="crit-design-1",
        determination=CriterionDetermination.MET,
        reviewer_comments="PRIVATE_CRITERION_REVIEWER_COMMENTS_DO_NOT_LEAK",
    )
    db.add(mcr)
    db.commit()

    res = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results/tasks",
        headers=headers,
    )
    assert res.status_code == status.HTTP_200_OK
    tasks = res.json()["tasks"]
    t1 = next(t for t in tasks if t["task_id"] == str(task1.id))
    t2 = next(t for t in tasks if t["task_id"] == str(task2.id))

    # Safe generic summaries returned instead of internal TaskEvaluation.summary
    assert t1["summary"] == "Evaluation complete."
    assert t2["summary"] == "Manual review complete."

    # Explicit candidate_feedback remains available
    assert (
        t2["candidate_feedback"]
        == "Explicit candidate-facing feedback: strong failover design."
    )
    assert t2["criteria"][0]["rationale"] == "Evaluated via manual review."

    # Internal notes, reviewer comments, and raw evaluator summaries are strictly absent
    assert "INTERNAL_AUTO_SUMMARY_SHOULD_NOT_LEAK" not in res.text
    assert "INTERNAL_MANUAL_SUMMARY_SHOULD_NOT_LEAK" not in res.text
    assert "PRIVATE_REVIEWER_INTERNAL_NOTES_DO_NOT_LEAK" not in res.text
    assert "PRIVATE_CRITERION_REVIEWER_COMMENTS_DO_NOT_LEAK" not in res.text
