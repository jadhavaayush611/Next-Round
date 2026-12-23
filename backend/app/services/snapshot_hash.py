import hashlib
import json
import uuid
from collections.abc import Sequence

from app.models.assessment_task import AssessmentTask
from app.models.task_submission import TaskSubmission


def compute_rubric_snapshot_hash(
    *,
    assessment_definition_id: uuid.UUID,
    version: int | None,
    tasks: Sequence[AssessmentTask],
) -> str:
    """
    Computes the canonical SHA-256 hash of an assessment definition's task and rubric snapshot.
    Expects `tasks` ordered deterministically (AssessmentTask.order_index.asc()).
    """
    rubric_payload = {
        "assessment_definition_id": str(assessment_definition_id),
        "version": version,
        "tasks": [
            {
                "task_id": str(t.id),
                "identifier": t.identifier,
                "order_index": t.order_index,
                "task_type": t.task_type.value,
                "payload": dict(t.payload) if t.payload else {},
                "evaluation_mode": (
                    t.rubric.evaluation_mode.value if t.rubric else None
                ),
                "criteria": (
                    list(t.rubric.criteria) if t.rubric and t.rubric.criteria else []
                ),
                "metadata": (
                    dict(t.rubric.rubric_metadata)
                    if t.rubric and t.rubric.rubric_metadata
                    else {}
                ),
            }
            for t in tasks
        ],
    }
    rubric_canonical = json.dumps(
        rubric_payload, sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha256(rubric_canonical.encode("utf-8")).hexdigest()


def compute_submission_snapshot_hash(
    *,
    attempt_id: uuid.UUID,
    attempt_number: int,
    submissions: Sequence[TaskSubmission],
) -> str:
    """
    Computes the canonical SHA-256 hash of a candidate attempt's task submissions.
    Expects `submissions` ordered deterministically (TaskSubmission.task_id.asc()).
    """
    submission_payload = {
        "attempt_id": str(attempt_id),
        "attempt_number": attempt_number,
        "submissions": [
            {
                "task_id": str(s.task_id),
                "revision": s.revision,
                "status": s.status.value,
                "payload": (dict(s.submission_payload) if s.submission_payload else {}),
            }
            for s in submissions
        ],
    }
    sub_canonical = json.dumps(
        submission_payload, sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha256(sub_canonical.encode("utf-8")).hexdigest()
