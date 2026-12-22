import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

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
    EvaluationRunStatus,
    ParticipationStatus,
    ReviewAssignmentStatus,
)
from app.models.evaluation_rubric import EvaluationMode, EvaluationRubric
from app.models.user import User
from app.repositories.evaluation import EvaluationRunRepository
from app.services.assessment_attempt_service import AssessmentAttemptService
from app.services.snapshot_hash import (
    compute_rubric_snapshot_hash,
    compute_submission_snapshot_hash,
)
from app.workers.evaluator import ClaimedRunContext, EvaluatorFatalError
from app.workers.evaluators.standard import StandardAssessmentEvaluator
from app.workers.worker import EvaluationWorker


def _get_session_factory(db: Session) -> Callable[[], Session]:
    bind = db.get_bind()
    return sessionmaker(bind=bind, autocommit=False, autoflush=False)


def _create_user(db: Session, prefix: str = "manual_user") -> User:
    uid = uuid.uuid4().hex[:8]
    user = User(
        email=f"{prefix}_{uid}@nextround.in",
        name=f"Manual User {uid}",
        hashed_password="hashed_pwd",
        username=f"{prefix}_{uid}",
    )
    db.add(user)
    db.flush()
    return user


def _create_definition_with_tasks(
    db: Session,
    tasks_spec: list[dict[str, Any]],
) -> tuple[AssessmentDefinition, list[AssessmentTask]]:
    uid = uuid.uuid4().hex[:6]
    definition = AssessmentDefinition(
        identifier=f"manual-def-{uid}",
        version=1,
        title=f"Manual Review Assessment {uid}",
        description="Assessment for manual review worker testing.",
        assessment_type=AssessmentType.PRACTICAL_CODING,
        difficulty=AssessmentDifficulty.INTERMEDIATE,
        duration_minutes=45,
        status=AssessmentStatus.PUBLISHED,
    )
    db.add(definition)
    db.flush()

    created_tasks: list[AssessmentTask] = []
    for idx, spec in enumerate(tasks_spec):
        task = AssessmentTask(
            assessment_definition_id=definition.id,
            identifier=spec["identifier"],
            order_index=idx,
            task_type=spec["task_type"],
            title=spec.get("title", f"Task {idx + 1}"),
            prompt=spec.get("prompt", "Complete the task."),
            payload=spec.get("payload", {}),
            task_metadata={},
        )
        db.add(task)
        db.flush()

        rubric = EvaluationRubric(
            task_id=task.id,
            evaluation_mode=spec["evaluation_mode"],
            criteria=spec["criteria"],
            rubric_metadata=spec.get("rubric_metadata", {}),
        )
        db.add(rubric)
        db.flush()
        created_tasks.append(task)

    return definition, created_tasks


def _run_worker_once(db: Session) -> bool:
    worker = EvaluationWorker(
        session_factory=_get_session_factory(db),
        poll_interval_seconds=0.1,
        lease_duration_seconds=30,
        heartbeat_interval_seconds=5.0,
        shutdown_timeout_seconds=2.0,
    )
    return worker.poll_and_process_once()


# ==============================================================================
# Manual-Only Tasks
# ==============================================================================


@pytest.mark.parametrize(
    "task_type,payload,submission_payload",
    [
        (
            TaskType.FREE_RESPONSE,
            {"min_words": 20},
            {
                "response_text": "Partitioned logs decouple producers and consumers.",
                "format": "markdown",
            },
        ),
        (
            TaskType.CODING,
            {"language": "python", "starter_code": "def solve(): pass"},
            {"code": "def solve(): return 42", "language": "python"},
        ),
        (
            TaskType.CODE_ANALYSIS,
            {"snippet": "for i in items: db.query(i)"},
            {
                "analysis": "N+1 query pattern inside loop.",
                "proposed_fix": None,
                "language": None,
            },
        ),
        (
            TaskType.MULTIPLE_CHOICE,
            {"choices": [{"id": "a", "text": "A"}, {"id": "b", "text": "B"}]},
            {"selected_option_ids": ["a"]},
        ),
    ],
)
def test_manual_only_task_persists_shell_and_routes_to_awaiting_manual_review(
    db: Session,
    task_type: TaskType,
    payload: dict[str, Any],
    submission_payload: dict[str, Any],
) -> None:
    user = _create_user(db)
    definition, [task] = _create_definition_with_tasks(
        db,
        [
            {
                "identifier": "task-manual-1",
                "task_type": task_type,
                "payload": payload,
                "evaluation_mode": EvaluationMode.RUBRIC_MANUAL,
                "criteria": [
                    {
                        "criterion_id": "crit-clarity",
                        "name": "Clarity",
                        "description": "Clear and accurate explanation.",
                    }
                ],
                "rubric_metadata": {"reviewer_notes": "Check edge cases"},
            }
        ],
    )

    service = AssessmentAttemptService(db)
    attempt = service.initialize_attempt(user.id, definition.id)
    attempt = service.start_attempt(attempt.id, user.id)
    service.save_task_submission(
        attempt.id,
        task.id,
        user.id,
        submission_payload=submission_payload,
        expected_revision=1,
    )
    submitted = service.submit_attempt(attempt.id, user.id)
    initial_run = EvaluationRunRepository(db).get_latest_run_for_attempt(submitted.id)
    assert initial_run is not None
    expected_rubric_hash = initial_run.rubric_snapshot_hash
    expected_sub_hash = initial_run.submission_snapshot_hash
    db.commit()

    assert _run_worker_once(db) is True

    db.expire_all()
    refreshed_attempt = db.get(AssessmentAttempt, attempt.id)
    assert refreshed_attempt is not None
    assert refreshed_attempt.status == AttemptStatus.MANUAL_REVIEW_PENDING

    run = EvaluationRunRepository(db).get_latest_run_with_details(attempt.id)
    assert run is not None
    assert run.status == EvaluationRunStatus.AWAITING_MANUAL_REVIEW
    assert run.completed_at is None
    assert run.lease_token is None
    assert run.worker_id is None
    assert run.rubric_snapshot_hash == expected_rubric_hash
    assert run.submission_snapshot_hash == expected_sub_hash

    assert len(run.task_evaluations) == 1
    te = run.task_evaluations[0]
    assert te.evaluation_mode == EvaluationMode.RUBRIC_MANUAL
    assert te.participation_status == ParticipationStatus.ATTEMPTED
    assert te.is_automated_complete is True
    assert te.is_manual_complete is False
    assert te.assignment_status == ReviewAssignmentStatus.UNASSIGNED
    assert te.assigned_reviewer_id is None
    assert te.submission_payload_snapshot == submission_payload
    assert te.rubric_metadata_snapshot == {"reviewer_notes": "Check edge cases"}
    assert te.criterion_evaluations == []


def test_unattempted_manual_task_records_unattempted_shell(db: Session) -> None:
    user = _create_user(db)
    definition, [task] = _create_definition_with_tasks(
        db,
        [
            {
                "identifier": "task-manual-unattempted",
                "task_type": TaskType.FREE_RESPONSE,
                "evaluation_mode": EvaluationMode.RUBRIC_MANUAL,
                "criteria": [
                    {
                        "criterion_id": "crit-depth",
                        "name": "Depth",
                        "description": "Technical depth.",
                    }
                ],
            }
        ],
    )

    service = AssessmentAttemptService(db)
    attempt = service.initialize_attempt(user.id, definition.id)
    attempt = service.start_attempt(attempt.id, user.id)
    service.submit_attempt(attempt.id, user.id)
    db.commit()

    assert _run_worker_once(db) is True

    db.expire_all()
    run = EvaluationRunRepository(db).get_latest_run_with_details(attempt.id)
    assert run is not None
    assert run.status == EvaluationRunStatus.AWAITING_MANUAL_REVIEW
    te = run.task_evaluations[0]
    assert te.participation_status == ParticipationStatus.UNATTEMPTED
    assert te.submission_payload_snapshot == {}
    assert te.is_automated_complete is True
    assert te.is_manual_complete is False
    assert te.criterion_evaluations == []


# ==============================================================================
# Semi-Automated Tasks (Option A)
# ==============================================================================


def test_semi_automated_mcq_evaluates_only_explicit_automated_criteria(
    db: Session,
) -> None:
    user = _create_user(db)
    criteria = [
        {
            "criterion_id": "crit-auto-flag",
            "name": "Auto Option Check",
            "description": "Checks selected choice.",
            "is_automated": True,
        },
        {
            "criterion_id": "crit-auto-mode",
            "name": "Auto Mode Check",
            "description": "Checks selected choice via mode.",
            "evaluation_mode": "AUTOMATED",
        },
        {
            "criterion_id": "crit-manual-justification",
            "name": "Written Justification",
            "description": "Requires human review; must not be auto-graded.",
        },
    ]
    definition, [task] = _create_definition_with_tasks(
        db,
        [
            {
                "identifier": "task-semi-mcq",
                "task_type": TaskType.MULTIPLE_CHOICE,
                "payload": {
                    "choices": [
                        {"id": "opt-a", "text": "A"},
                        {"id": "opt-b", "text": "B"},
                    ],
                    "multi_select": False,
                },
                "evaluation_mode": EvaluationMode.RUBRIC_SEMI_AUTOMATED,
                "criteria": criteria,
                "rubric_metadata": {"correct_option_ids": ["opt-b"]},
            }
        ],
    )

    service = AssessmentAttemptService(db)
    attempt = service.initialize_attempt(user.id, definition.id)
    attempt = service.start_attempt(attempt.id, user.id)
    service.save_task_submission(
        attempt.id,
        task.id,
        user.id,
        submission_payload={"selected_option_ids": ["opt-b"]},
        expected_revision=1,
    )
    service.submit_attempt(attempt.id, user.id)
    db.commit()

    assert _run_worker_once(db) is True

    db.expire_all()
    refreshed_attempt = db.get(AssessmentAttempt, attempt.id)
    assert refreshed_attempt is not None
    assert refreshed_attempt.status == AttemptStatus.MANUAL_REVIEW_PENDING

    run = EvaluationRunRepository(db).get_latest_run_with_details(attempt.id)
    assert run is not None
    assert run.status == EvaluationRunStatus.AWAITING_MANUAL_REVIEW

    te = run.task_evaluations[0]
    assert te.evaluation_mode == EvaluationMode.RUBRIC_SEMI_AUTOMATED
    assert te.is_automated_complete is True
    assert te.is_manual_complete is False
    assert te.assignment_status == ReviewAssignmentStatus.UNASSIGNED
    assert len(te.rubric_criteria_snapshot) == 3

    evaluated_cids = {ce.criterion_id for ce in te.criterion_evaluations}
    assert evaluated_cids == {"crit-auto-flag", "crit-auto-mode"}
    assert "crit-manual-justification" not in evaluated_cids
    assert all(
        ce.determination == CriterionDetermination.MET and ce.is_final
        for ce in te.criterion_evaluations
    )


def test_semi_automated_non_mcq_with_zero_automated_criteria_creates_shell(
    db: Session,
) -> None:
    user = _create_user(db)
    definition, [task] = _create_definition_with_tasks(
        db,
        [
            {
                "identifier": "task-semi-free",
                "task_type": TaskType.FREE_RESPONSE,
                "evaluation_mode": EvaluationMode.RUBRIC_SEMI_AUTOMATED,
                "criteria": [
                    {
                        "criterion_id": "crit-1",
                        "name": "Reasoning",
                        "description": "Unmarked criterion goes to manual review.",
                    }
                ],
                "rubric_metadata": {},
            }
        ],
    )

    service = AssessmentAttemptService(db)
    attempt = service.initialize_attempt(user.id, definition.id)
    attempt = service.start_attempt(attempt.id, user.id)
    service.save_task_submission(
        attempt.id,
        task.id,
        user.id,
        submission_payload={"response_text": "My reasoning."},
        expected_revision=1,
    )
    service.submit_attempt(attempt.id, user.id)
    db.commit()

    assert _run_worker_once(db) is True

    db.expire_all()
    refreshed_attempt = db.get(AssessmentAttempt, attempt.id)
    assert refreshed_attempt is not None
    assert refreshed_attempt.status == AttemptStatus.MANUAL_REVIEW_PENDING

    run = EvaluationRunRepository(db).get_latest_run_with_details(attempt.id)
    assert run is not None
    assert run.status == EvaluationRunStatus.AWAITING_MANUAL_REVIEW
    te = run.task_evaluations[0]
    assert te.evaluation_mode == EvaluationMode.RUBRIC_SEMI_AUTOMATED
    assert te.is_automated_complete is True
    assert te.is_manual_complete is False
    assert te.assignment_status == ReviewAssignmentStatus.UNASSIGNED
    assert te.criterion_evaluations == []


def test_semi_automated_non_mcq_with_automated_criteria_fails_explicitly(
    db: Session,
) -> None:
    user = _create_user(db)
    definition, [task] = _create_definition_with_tasks(
        db,
        [
            {
                "identifier": "task-semi-coding-auto",
                "task_type": TaskType.CODING,
                "evaluation_mode": EvaluationMode.RUBRIC_SEMI_AUTOMATED,
                "criteria": [
                    {
                        "criterion_id": "crit-unit-tests",
                        "name": "Unit Tests",
                        "description": "Automated test suite.",
                        "is_automated": True,
                    },
                    {
                        "criterion_id": "crit-style",
                        "name": "Code Style",
                        "description": "Manual style check.",
                    },
                ],
                "rubric_metadata": {"automated_criterion_ids": ["crit-unit-tests"]},
            }
        ],
    )

    service = AssessmentAttemptService(db)
    attempt = service.initialize_attempt(user.id, definition.id)
    attempt = service.start_attempt(attempt.id, user.id)
    service.save_task_submission(
        attempt.id,
        task.id,
        user.id,
        submission_payload={"code": "def f(): return 1", "language": "python"},
        expected_revision=1,
    )
    service.submit_attempt(attempt.id, user.id)
    db.commit()

    assert _run_worker_once(db) is True

    db.expire_all()
    refreshed_attempt = db.get(AssessmentAttempt, attempt.id)
    assert refreshed_attempt is not None
    assert refreshed_attempt.status == AttemptStatus.SUBMITTED

    run = EvaluationRunRepository(db).get_latest_run_with_details(attempt.id)
    assert run is not None
    assert run.status == EvaluationRunStatus.FAILED
    assert run.error_message is not None
    assert "CODING" in run.error_message
    assert run.task_evaluations == []


def test_automated_non_mcq_still_fails_explicitly(db: Session) -> None:
    user = _create_user(db)
    definition, [task] = _create_definition_with_tasks(
        db,
        [
            {
                "identifier": "task-auto-free",
                "task_type": TaskType.FREE_RESPONSE,
                "evaluation_mode": EvaluationMode.AUTOMATED,
                "criteria": [
                    {
                        "criterion_id": "crit-1",
                        "name": "Auto",
                        "description": "Unsupported automated free response.",
                    }
                ],
            }
        ],
    )
    attempt = AssessmentAttempt(
        user_id=user.id,
        assessment_definition_id=definition.id,
        status=AttemptStatus.SUBMITTED,
        attempt_number=1,
        started_at=datetime.now(UTC),
        submitted_at=datetime.now(UTC),
    )
    db.add(attempt)
    db.flush()

    rubric_hash = compute_rubric_snapshot_hash(
        assessment_definition_id=definition.id,
        version=definition.version,
        tasks=[task],
    )
    submission_hash = compute_submission_snapshot_hash(
        attempt_id=attempt.id,
        attempt_number=attempt.attempt_number,
        submissions=[],
    )

    evaluator = StandardAssessmentEvaluator(session_factory=_get_session_factory(db))
    context = ClaimedRunContext(
        run_id=uuid.uuid4(),
        attempt_id=attempt.id,
        assessment_definition_id=definition.id,
        run_number=1,
        evaluator_name="standard_assessment_evaluator",
        evaluator_version="v1.0.0",
        schema_version=1,
        rubric_snapshot_hash=rubric_hash,
        submission_snapshot_hash=submission_hash,
        delivery_attempts=0,
        max_delivery_attempts=3,
        lease_token=uuid.uuid4(),
        worker_id="w1",
    )

    with pytest.raises(
        EvaluatorFatalError, match="unsupported task type 'FREE_RESPONSE'"
    ):
        evaluator.evaluate(context)


# ==============================================================================
# Mixed-Mode Attempts & Candidate-Facing Privacy
# ==============================================================================


def test_mixed_mode_attempt_and_candidate_results_privacy(
    client: TestClient, db: Session
) -> None:
    user = _create_user(db, prefix="mixed")
    definition, [mcq_task, semi_task, manual_task] = _create_definition_with_tasks(
        db,
        [
            {
                "identifier": "task-mcq",
                "task_type": TaskType.MULTIPLE_CHOICE,
                "title": "Auto MCQ",
                "payload": {
                    "choices": [
                        {"id": "opt-a", "text": "A"},
                        {"id": "opt-b", "text": "B"},
                    ],
                    "multi_select": False,
                },
                "evaluation_mode": EvaluationMode.AUTOMATED,
                "criteria": [
                    {
                        "criterion_id": "crit-mcq",
                        "name": "Correctness",
                        "description": "Selects right answer.",
                    }
                ],
                "rubric_metadata": {"correct_option_ids": ["opt-a"]},
            },
            {
                "identifier": "task-semi",
                "task_type": TaskType.MULTIPLE_CHOICE,
                "title": "Semi MCQ",
                "payload": {
                    "choices": [
                        {"id": "opt-1", "text": "One"},
                        {"id": "opt-2", "text": "Two"},
                    ],
                    "multi_select": False,
                },
                "evaluation_mode": EvaluationMode.RUBRIC_SEMI_AUTOMATED,
                "criteria": [
                    {
                        "criterion_id": "crit-semi-auto",
                        "name": "Auto Check",
                        "description": "Auto checked.",
                        "is_automated": True,
                    },
                    {
                        "criterion_id": "crit-semi-manual",
                        "name": "Manual Check",
                        "description": "Manually reviewed.",
                    },
                ],
                "rubric_metadata": {"correct_option_ids": ["opt-2"]},
            },
            {
                "identifier": "task-manual",
                "task_type": TaskType.FREE_RESPONSE,
                "title": "Manual Essay",
                "evaluation_mode": EvaluationMode.RUBRIC_MANUAL,
                "criteria": [
                    {
                        "criterion_id": "crit-essay",
                        "name": "Design Quality",
                        "description": "Evaluated by human reviewer.",
                    }
                ],
                "rubric_metadata": {"secret_answer_key": "must-never-leak"},
            },
        ],
    )

    service = AssessmentAttemptService(db)
    attempt = service.initialize_attempt(user.id, definition.id)
    attempt = service.start_attempt(attempt.id, user.id)
    service.save_task_submission(
        attempt.id,
        mcq_task.id,
        user.id,
        submission_payload={"selected_option_ids": ["opt-a"]},
        expected_revision=1,
    )
    service.save_task_submission(
        attempt.id,
        semi_task.id,
        user.id,
        submission_payload={"selected_option_ids": ["opt-2"]},
        expected_revision=1,
    )
    service.save_task_submission(
        attempt.id,
        manual_task.id,
        user.id,
        submission_payload={"response_text": "Essay text"},
        expected_revision=1,
    )
    service.submit_attempt(attempt.id, user.id)
    db.commit()

    assert _run_worker_once(db) is True

    db.expire_all()
    run = EvaluationRunRepository(db).get_latest_run_with_details(attempt.id)
    assert run is not None
    assert run.status == EvaluationRunStatus.AWAITING_MANUAL_REVIEW
    assert len(run.task_evaluations) == 3

    te_by_task = {te.task_id: te for te in run.task_evaluations}
    assert te_by_task[mcq_task.id].is_manual_complete is True
    assert len(te_by_task[mcq_task.id].criterion_evaluations) == 1
    assert te_by_task[semi_task.id].is_manual_complete is False
    assert len(te_by_task[semi_task.id].criterion_evaluations) == 1
    assert te_by_task[manual_task.id].is_manual_complete is False
    assert len(te_by_task[manual_task.id].criterion_evaluations) == 0

    # Candidate-facing results API hides pending manual/semi-automated details
    token = create_access_token(subject=user.id)
    headers = {"Authorization": f"Bearer {token}"}
    res = client.get(
        f"/api/v1/assessments/attempts/{attempt.id}/results/tasks", headers=headers
    )
    assert res.status_code == status.HTTP_200_OK
    body = res.json()

    assert body["summary"]["attempt_status"] == "MANUAL_REVIEW_PENDING"
    assert body["summary"]["evaluation_status"] == "AWAITING_MANUAL_REVIEW"
    assert body["summary"]["is_final"] is False
    assert body["summary"]["total_tasks"] == 3
    assert body["summary"]["evaluated_tasks"] == 1

    tasks_by_id = {t["task_identifier"]: t for t in body["tasks"]}
    assert tasks_by_id["task-mcq"]["is_final"] is True
    assert len(tasks_by_id["task-mcq"]["criteria"]) == 1

    # Semi-automated and manual tasks remain hidden until manual review finalizes
    assert tasks_by_id["task-semi"]["is_final"] is False
    assert tasks_by_id["task-semi"]["criteria"] == []
    assert tasks_by_id["task-semi"]["candidate_feedback"] is None
    assert tasks_by_id["task-manual"]["is_final"] is False
    assert tasks_by_id["task-manual"]["criteria"] == []
    assert tasks_by_id["task-manual"]["candidate_feedback"] is None
    assert "must-never-leak" not in res.text
