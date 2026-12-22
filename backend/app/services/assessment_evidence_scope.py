import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.evaluation import EvaluationRun, EvaluationRunStatus
from app.models.evidence_item import EvidenceItem, EvidenceType


def extract_assessment_evidence_scope(
    item: EvidenceItem,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID | None] | None:
    """
    Extracts (attempt_id, evaluation_run_id, task_id) from a projected
    ASSESSMENT_RESULT EvidenceItem's observed_data.
    Returns None for non-assessment items or legacy/synthetic fixtures lacking
    attempt_id or evaluation_run_id so backwards compatibility is preserved.
    """
    if item.evidence_type != EvidenceType.ASSESSMENT_RESULT:
        return None
    data = item.observed_data
    if not isinstance(data, dict):
        return None

    raw_attempt_id = data.get("attempt_id")
    raw_run_id = data.get("evaluation_run_id")
    if not raw_attempt_id or not raw_run_id:
        return None

    try:
        attempt_id = uuid.UUID(str(raw_attempt_id))
        run_id = uuid.UUID(str(raw_run_id))
    except (ValueError, TypeError):
        return None

    task_id: uuid.UUID | None = None
    raw_task_id = data.get("task_id")
    if raw_task_id:
        try:
            task_id = uuid.UUID(str(raw_task_id))
        except (ValueError, TypeError):
            task_id = None

    return attempt_id, run_id, task_id


def get_current_assessment_item_ids(
    db: Session,
    items: Sequence[EvidenceItem],
) -> set[uuid.UUID]:
    """
    Resolves which EvidenceItems are current for read-only coverage and role-gap analysis.

    - Non-assessment items and legacy/synthetic ASSESSMENT_RESULT items lacking
      (attempt_id, evaluation_run_id) in observed_data are always included.
    - Projected ASSESSMENT_RESULT items are scoped per (attempt_id, task_id) and
      included only when their evaluation_run_id matches the highest-run_number
      COMPLETED EvaluationRun for that attempt_id.
    - Newer PENDING, RUNNING, FAILED, CANCELLED, or AWAITING_MANUAL_REVIEW runs
      do not suppress a previously completed run.
    """
    current_ids: set[uuid.UUID] = set()
    scoped_items: list[tuple[EvidenceItem, uuid.UUID, uuid.UUID, uuid.UUID | None]] = []
    attempt_ids: set[uuid.UUID] = set()

    for item in items:
        scope = extract_assessment_evidence_scope(item)
        if scope is None:
            current_ids.add(item.id)
        else:
            attempt_id, run_id, task_id = scope
            scoped_items.append((item, attempt_id, run_id, task_id))
            attempt_ids.add(attempt_id)

    if not scoped_items:
        return current_ids

    stmt = select(
        EvaluationRun.attempt_id,
        EvaluationRun.id,
        EvaluationRun.run_number,
    ).where(
        EvaluationRun.attempt_id.in_(attempt_ids),
        EvaluationRun.status == EvaluationRunStatus.COMPLETED,
    )
    latest_completed_by_attempt: dict[uuid.UUID, tuple[int, uuid.UUID]] = {}
    for attempt_id, run_id, run_number in db.execute(stmt).all():
        existing = latest_completed_by_attempt.get(attempt_id)
        if existing is None or run_number > existing[0]:
            latest_completed_by_attempt[attempt_id] = (run_number, run_id)

    selected_by_task: dict[tuple[uuid.UUID, uuid.UUID], EvidenceItem] = {}
    for item, attempt_id, run_id, task_id in scoped_items:
        latest = latest_completed_by_attempt.get(attempt_id)
        if latest is None or latest[1] != run_id:
            continue
        scope_key = (attempt_id, task_id if task_id is not None else item.id)
        prev = selected_by_task.get(scope_key)
        if prev is None or (item.observed_at, item.id) > (prev.observed_at, prev.id):
            selected_by_task[scope_key] = item

    for selected_item in selected_by_task.values():
        current_ids.add(selected_item.id)

    return current_ids
