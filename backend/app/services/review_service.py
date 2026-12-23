import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.evaluation import (
    EvaluationRunStatus,
    ManualCriterionReview,
    ManualReview,
    ManualReviewStatus,
    ParticipationStatus,
    ReviewAssignmentStatus,
    TaskEvaluation,
)
from app.models.evaluation_rubric import EvaluationMode
from app.repositories.evaluation import (
    ManualReviewRepository,
    TaskEvaluationRepository,
    _extract_valid_criterion_ids,
)
from app.schemas.assessment import build_candidate_payload
from app.schemas.evaluation_result import (
    CriterionResultResponse,
    sanitize_observed_facts,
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
    ReviewQueueFilters,
    ReviewQueueItemResponse,
    ReviewQueueResponse,
    ReviewTaskWorkspaceResponse,
)
from app.services.assessment_evidence_projection_service import (
    AssessmentEvidenceProjectionService,
)
from app.workers.evaluators.manual import extract_automated_criterion_ids


class ReviewTaskNotFoundError(Exception):
    """Raised when a review task evaluation or draft is not found or not accessible."""


class ReviewConflictError(Exception):
    """Raised on claim conflict, self-review, duplicate draft, or immutable review."""


class ReviewValidationError(Exception):
    """Raised when criterion inputs violate rubric snapshot or mode rules."""


class ReviewService:
    """Service layer for reviewer queue, workspace, claiming, and draft workflows."""

    def __init__(self, db: Session) -> None:
        self.db = db
        self.task_eval_repo = TaskEvaluationRepository(db)
        self.manual_review_repo = ManualReviewRepository(db)

    def list_queue(
        self,
        reviewer_id: uuid.UUID,
        filters: ReviewQueueFilters,
    ) -> ReviewQueueResponse:
        """List pending manual/semi-automated review tasks from latest runs."""
        items, total = self.task_eval_repo.list_review_queue(
            reviewer_id=reviewer_id,
            assignment_status=filters.assignment_status,
            assessment_definition_id=filters.assessment_definition_id,
            mine_only=filters.mine_only,
            limit=filters.limit,
            offset=filters.offset,
        )

        mapped_items: list[ReviewQueueItemResponse] = []
        for te in items:
            run = te.evaluation_run
            attempt = run.attempt
            definition = attempt.assessment_definition
            task = te.task

            has_my_draft = any(
                mr.reviewer_id == reviewer_id and mr.status == ManualReviewStatus.DRAFT
                for mr in (te.manual_reviews or [])
            )

            mapped_items.append(
                ReviewQueueItemResponse(
                    task_evaluation_id=te.id,
                    evaluation_run_id=te.evaluation_run_id,
                    attempt_id=te.attempt_id,
                    assessment_definition_id=te.assessment_definition_id,
                    assessment_title=definition.title,
                    task_id=te.task_id,
                    task_identifier=task.identifier,
                    task_title=task.title,
                    task_type=task.task_type,
                    participation_status=te.participation_status,
                    evaluation_mode=te.evaluation_mode,
                    assignment_status=te.assignment_status,
                    is_assigned_to_me=(te.assigned_reviewer_id == reviewer_id),
                    has_my_draft=has_my_draft,
                    submitted_at=attempt.submitted_at,
                    created_at=te.created_at,
                    updated_at=te.updated_at,
                )
            )

        return ReviewQueueResponse(
            items=mapped_items,
            total=total,
            limit=filters.limit,
            offset=filters.offset,
        )

    def get_workspace(
        self,
        task_evaluation_id: uuid.UUID,
        reviewer_id: uuid.UUID,
    ) -> ReviewTaskWorkspaceResponse:
        """
        Retrieve a sanitized reviewer workspace for a pending manual/semi-automated task.
        Exposes only the caller's own draft and submitted history, allowlisted
        reviewer instructions, and read-only finalized automated criteria (for
        semi-automated tasks).
        """
        te = self.task_eval_repo.get_review_workspace_task(task_evaluation_id)
        if te is None:
            raise ReviewTaskNotFoundError(
                f"Review task '{task_evaluation_id}' was not found."
            )

        run = te.evaluation_run
        attempt = run.attempt
        definition = attempt.assessment_definition
        task = te.task

        safe_task_payload = build_candidate_payload(
            task.task_type, te.task_payload_snapshot
        )
        submission_payload = (
            dict(te.submission_payload_snapshot or {})
            if te.participation_status == ParticipationStatus.ATTEMPTED
            else {}
        )

        rubric_criteria, criteria_meta = self._map_rubric_criteria(
            te.rubric_criteria_snapshot
        )
        reviewer_instructions = self._extract_reviewer_instructions(
            te.rubric_metadata_snapshot
        )
        automated_results = self._map_automated_results(te, criteria_meta)

        my_reviews = [
            mr for mr in (te.manual_reviews or []) if mr.reviewer_id == reviewer_id
        ]
        active_draft: ManualReviewResponse | None = None
        submitted_reviews: list[ManualReviewResponse] = []
        for mr in sorted(my_reviews, key=lambda r: r.revision):
            if mr.status == ManualReviewStatus.DRAFT and active_draft is None:
                active_draft = self._map_manual_review(mr)
            elif mr.status == ManualReviewStatus.SUBMITTED:
                submitted_reviews.append(self._map_manual_review(mr))

        return ReviewTaskWorkspaceResponse(
            task_evaluation_id=te.id,
            evaluation_run_id=te.evaluation_run_id,
            attempt_id=te.attempt_id,
            assessment_definition_id=te.assessment_definition_id,
            assessment_title=definition.title,
            task_id=te.task_id,
            task_identifier=task.identifier,
            task_title=task.title,
            task_prompt=task.prompt,
            task_type=task.task_type,
            participation_status=te.participation_status,
            evaluation_mode=te.evaluation_mode,
            assignment_status=te.assignment_status,
            is_assigned_to_me=(te.assigned_reviewer_id == reviewer_id),
            is_manual_complete=te.is_manual_complete,
            task_payload=safe_task_payload,
            submission_payload=submission_payload,
            rubric_criteria=rubric_criteria,
            automated_results=automated_results,
            reviewer_instructions=reviewer_instructions,
            active_draft=active_draft,
            submitted_reviews=submitted_reviews,
            created_at=te.created_at,
            updated_at=te.updated_at,
        )

    def claim_task(
        self,
        task_evaluation_id: uuid.UUID,
        reviewer_id: uuid.UUID,
    ) -> ReviewClaimResponse:
        """
        Atomically claim an unassigned eligible task for manual review.
        Idempotent when already claimed by the same reviewer.
        Rejects competing reviewer claims and self-reviews with ReviewConflictError.
        """
        locked = self.task_eval_repo.get_locked_eligible_task_for_review(
            task_evaluation_id
        )
        if locked is None:
            raise ReviewTaskNotFoundError(
                f"Review task '{task_evaluation_id}' was not found."
            )
        te, attempt = locked

        if attempt.user_id == reviewer_id:
            raise ReviewConflictError(
                "Reviewer cannot review their own assessment attempt."
            )

        if (
            te.assignment_status == ReviewAssignmentStatus.FINALIZED
            or te.is_manual_complete
        ):
            raise ReviewConflictError(
                f"Review task '{task_evaluation_id}' is already finalized."
            )

        if (
            te.assigned_reviewer_id is not None
            and te.assigned_reviewer_id != reviewer_id
        ):
            raise ReviewConflictError(
                f"Review task '{task_evaluation_id}' is already claimed by another reviewer."
            )

        if (
            te.assigned_reviewer_id == reviewer_id
            and te.assignment_status == ReviewAssignmentStatus.IN_REVIEW
        ):
            return ReviewClaimResponse(
                task_evaluation_id=te.id,
                assignment_status=te.assignment_status,
                assigned_reviewer_id=reviewer_id,
                claimed_at=te.updated_at,
            )

        now = datetime.now(UTC)
        te.assigned_reviewer_id = reviewer_id
        te.assignment_status = ReviewAssignmentStatus.IN_REVIEW
        te.updated_at = now
        self.db.flush()
        self.db.commit()
        self.db.refresh(te)

        return ReviewClaimResponse(
            task_evaluation_id=te.id,
            assignment_status=te.assignment_status,
            assigned_reviewer_id=reviewer_id,
            claimed_at=te.updated_at,
        )

    def create_draft(
        self,
        task_evaluation_id: uuid.UUID,
        reviewer_id: uuid.UUID,
        payload: ManualReviewDraftCreate,
    ) -> ManualReviewResponse:
        """
        Create a new DRAFT manual review for a task claimed by the caller.
        Rejects unassigned/other-claimed tasks, self-reviews, and duplicate active drafts.
        """
        locked = self.task_eval_repo.get_locked_eligible_task_for_review(
            task_evaluation_id
        )
        if locked is None:
            raise ReviewTaskNotFoundError(
                f"Review task '{task_evaluation_id}' was not found."
            )
        te, attempt = locked

        if attempt.user_id == reviewer_id:
            raise ReviewConflictError(
                "Reviewer cannot review their own assessment attempt."
            )

        if (
            te.assignment_status != ReviewAssignmentStatus.IN_REVIEW
            or te.assigned_reviewer_id != reviewer_id
        ):
            raise ReviewConflictError(
                "Task evaluation must be claimed by the reviewer before creating a draft."
            )

        if self.manual_review_repo.get_active_draft(te.id, reviewer_id) is not None:
            raise ReviewConflictError(
                "An active draft already exists for this task evaluation."
            )

        self._validate_criterion_inputs(te, payload.criterion_reviews)

        max_rev = self.manual_review_repo.get_max_revision(te.id, reviewer_id)
        review = ManualReview(
            task_evaluation_id=te.id,
            reviewer_id=reviewer_id,
            revision=max_rev + 1,
            status=ManualReviewStatus.DRAFT,
            candidate_feedback=payload.candidate_feedback,
            internal_notes=payload.internal_notes,
        )

        try:
            self.db.add(review)
            self.db.flush()

            for item in payload.criterion_reviews:
                self.db.add(
                    ManualCriterionReview(
                        manual_review_id=review.id,
                        criterion_id=item.criterion_id,
                        determination=item.determination,
                        reviewer_comments=item.reviewer_comments,
                    )
                )
            self.db.flush()
            self.db.commit()
            self.db.refresh(review)
        except IntegrityError as exc:
            self.db.rollback()
            raise ReviewConflictError(
                "An active draft already exists or conflicts with a concurrent update."
            ) from exc

        refreshed = self.manual_review_repo.get_by_id(review.id)
        return self._map_manual_review(refreshed or review)

    def update_draft(
        self,
        review_id: uuid.UUID,
        reviewer_id: uuid.UUID,
        payload: ManualReviewDraftUpdate,
    ) -> ManualReviewResponse:
        """
        Partially update an active DRAFT manual review owned by the caller.
        Follows strict lock order: EvaluationRun -> TaskEvaluation -> ManualReview.
        """
        initial = self.manual_review_repo.get_by_id(review_id)
        if initial is None or initial.reviewer_id != reviewer_id:
            raise ReviewTaskNotFoundError(f"Review draft '{review_id}' was not found.")

        if initial.status != ManualReviewStatus.DRAFT:
            raise ReviewConflictError(
                "Submitted manual reviews are immutable and cannot be modified."
            )

        locked = self.task_eval_repo.get_locked_eligible_task_for_review(
            initial.task_evaluation_id
        )
        if locked is None:
            raise ReviewConflictError(
                "Task evaluation is no longer eligible for draft updates."
            )
        te, attempt = locked

        if attempt.user_id == reviewer_id:
            raise ReviewConflictError(
                "Reviewer cannot review their own assessment attempt."
            )

        locked_review = self.manual_review_repo.get_by_id(review_id, for_update=True)
        if locked_review is None or locked_review.reviewer_id != reviewer_id:
            raise ReviewTaskNotFoundError(f"Review draft '{review_id}' was not found.")
        if locked_review.status != ManualReviewStatus.DRAFT:
            raise ReviewConflictError(
                "Submitted manual reviews are immutable and cannot be modified."
            )

        if "criterion_reviews" in payload.model_fields_set:
            if payload.criterion_reviews is None:
                raise ReviewValidationError(
                    "criterion_reviews cannot be null when provided."
                )
            self._validate_criterion_inputs(te, payload.criterion_reviews)

        try:
            if "candidate_feedback" in payload.model_fields_set:
                locked_review.candidate_feedback = payload.candidate_feedback
            if "internal_notes" in payload.model_fields_set:
                locked_review.internal_notes = payload.internal_notes
            locked_review.updated_at = datetime.now(UTC)

            if "criterion_reviews" in payload.model_fields_set:
                new_items = [
                    ManualCriterionReview(
                        manual_review_id=locked_review.id,
                        criterion_id=item.criterion_id,
                        determination=item.determination,
                        reviewer_comments=item.reviewer_comments,
                    )
                    for item in (payload.criterion_reviews or [])
                ]
                self.manual_review_repo.replace_criterion_reviews(
                    locked_review, new_items
                )

            self.db.flush()
            self.db.commit()
            self.db.refresh(locked_review)
        except IntegrityError as exc:
            self.db.rollback()
            raise ReviewConflictError(
                "Draft update conflicted with a concurrent modification."
            ) from exc

        refreshed = self.manual_review_repo.get_by_id(locked_review.id)
        return self._map_manual_review(refreshed or locked_review)

    def submit_review(
        self,
        review_id: uuid.UUID,
        reviewer_id: uuid.UUID,
    ) -> ManualReviewSubmitResponse:
        """
        Atomically submit a DRAFT manual review, finalize its TaskEvaluation,
        and complete the parent EvaluationRun and AssessmentAttempt iff all tasks
        in the run are complete.

        Lock order: EvaluationRun -> TaskEvaluation -> ManualReview -> AssessmentAttempt.
        Repeated submission by the owning reviewer is idempotent.
        """
        initial = self.manual_review_repo.get_by_id(review_id)
        if initial is None or initial.reviewer_id != reviewer_id:
            raise ReviewTaskNotFoundError(f"Review draft '{review_id}' was not found.")

        locked = self.task_eval_repo.get_locked_task_for_submission(
            initial.task_evaluation_id
        )
        if locked is None:
            raise ReviewTaskNotFoundError(
                f"Review task '{initial.task_evaluation_id}' was not found."
            )
        locked_run, locked_te, attempt = locked

        if attempt.user_id == reviewer_id:
            raise ReviewConflictError(
                "Reviewer cannot review their own assessment attempt."
            )

        locked_review = self.manual_review_repo.get_by_id(review_id, for_update=True)
        if locked_review is None or locked_review.reviewer_id != reviewer_id:
            raise ReviewTaskNotFoundError(f"Review draft '{review_id}' was not found.")

        # Idempotent re-submission check (after ownership, self-review, and latest-run checks)
        if locked_review.status == ManualReviewStatus.SUBMITTED:
            if locked_run.status not in (
                EvaluationRunStatus.AWAITING_MANUAL_REVIEW,
                EvaluationRunStatus.COMPLETED,
            ):
                raise ReviewConflictError(
                    "Evaluation run is not in a valid submitted state."
                )
            if not locked_te.is_manual_complete or locked_review.submitted_at is None:
                raise ReviewConflictError(
                    "Submitted review state is inconsistent with task evaluation."
                )
            return ManualReviewSubmitResponse(
                review=self._map_manual_review(locked_review),
                task_evaluation_id=locked_te.id,
                assignment_status=locked_te.assignment_status,
                is_manual_complete=locked_te.is_manual_complete,
                evaluation_run_status=locked_run.status,
                submitted_at=locked_review.submitted_at,
            )

        if locked_run.status != EvaluationRunStatus.AWAITING_MANUAL_REVIEW:
            raise ReviewConflictError("Evaluation run is not awaiting manual review.")

        if (
            locked_te.is_manual_complete
            or locked_te.assignment_status == ReviewAssignmentStatus.FINALIZED
        ):
            raise ReviewConflictError("Task evaluation is already finalized.")

        if (
            locked_te.assignment_status != ReviewAssignmentStatus.IN_REVIEW
            or locked_te.assigned_reviewer_id != reviewer_id
        ):
            raise ReviewConflictError(
                "Task evaluation must be claimed by the reviewer before submission."
            )

        self._validate_submission_completeness(locked_te, locked_review)

        now = datetime.now(UTC)
        run_completed = False
        initial_run_status = locked_run.status
        with self.db.begin_nested():
            rev_res = self.db.execute(
                update(ManualReview)
                .where(
                    ManualReview.id == locked_review.id,
                    ManualReview.status == ManualReviewStatus.DRAFT,
                )
                .values(
                    status=ManualReviewStatus.SUBMITTED,
                    submitted_at=now,
                    updated_at=now,
                )
            )
            if getattr(rev_res, "rowcount", 0) != 1:
                raise ReviewConflictError(
                    "Review submission conflicted with a concurrent state change."
                )

            if not self.task_eval_repo.conditional_finalize_task(locked_te.id, now):
                raise ReviewConflictError(
                    "Task evaluation could not be finalized due to a concurrent update."
                )

            if self.task_eval_repo.are_all_run_tasks_complete(locked_run.id):
                if not self.task_eval_repo.conditional_complete_run_and_attempt(
                    locked_run.id, attempt.id, now
                ):
                    raise ReviewConflictError(
                        "Evaluation run completion conflicted with a concurrent state change."
                    )
                run_completed = True

        resulting_run_status = (
            EvaluationRunStatus.COMPLETED if run_completed else initial_run_status
        )
        try:
            if run_completed:
                # Core updates above do not synchronize the ORM identity map;
                # expire cached entities so projection reads the flushed DB state.
                self.db.expire_all()
                AssessmentEvidenceProjectionService(self.db).project_completed_run(
                    locked_run.id
                )
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        self.db.expire_all()
        final_review = self.manual_review_repo.get_by_id(locked_review.id)
        assert final_review is not None
        assert final_review.submitted_at is not None

        return ManualReviewSubmitResponse(
            review=self._map_manual_review(final_review),
            task_evaluation_id=locked_te.id,
            assignment_status=ReviewAssignmentStatus.FINALIZED,
            is_manual_complete=True,
            evaluation_run_status=resulting_run_status,
            submitted_at=final_review.submitted_at,
        )

    @staticmethod
    def _validate_submission_completeness(
        te: TaskEvaluation,
        review: ManualReview,
    ) -> None:
        valid_ids = _extract_valid_criterion_ids(te.rubric_criteria_snapshot)
        automated_ids: set[str] = set()
        if te.evaluation_mode == EvaluationMode.RUBRIC_SEMI_AUTOMATED:
            automated_ids = extract_automated_criterion_ids(
                list(te.rubric_criteria_snapshot or []),
                dict(te.rubric_metadata_snapshot or {}),
            )

        required_manual_ids = valid_ids - automated_ids
        seen_ids: set[str] = set()
        for cr in review.criterion_reviews or []:
            if cr.criterion_id not in valid_ids:
                raise ReviewValidationError(
                    f"Criterion ID '{cr.criterion_id}' does not exist in rubric criteria."
                )
            if cr.criterion_id in automated_ids:
                raise ReviewValidationError(
                    f"Criterion ID '{cr.criterion_id}' is automated and cannot be manually reviewed."
                )
            if cr.criterion_id in seen_ids:
                raise ReviewValidationError(
                    f"Duplicate criterion ID '{cr.criterion_id}' in manual review."
                )
            seen_ids.add(cr.criterion_id)

        missing_ids = sorted(required_manual_ids - seen_ids)
        if missing_ids:
            raise ReviewValidationError(
                f"Missing required manual criterion determinations: {', '.join(missing_ids)}"
            )

    @staticmethod
    def _validate_criterion_inputs(
        te: TaskEvaluation,
        criterion_reviews: list[CriterionReviewInput],
    ) -> None:
        valid_ids = _extract_valid_criterion_ids(te.rubric_criteria_snapshot)
        automated_ids: set[str] = set()
        if te.evaluation_mode == EvaluationMode.RUBRIC_SEMI_AUTOMATED:
            automated_ids = extract_automated_criterion_ids(
                list(te.rubric_criteria_snapshot or []),
                dict(te.rubric_metadata_snapshot or {}),
            )

        for item in criterion_reviews:
            if item.criterion_id not in valid_ids:
                raise ReviewValidationError(
                    f"Criterion ID '{item.criterion_id}' does not exist in rubric criteria."
                )
            if item.criterion_id in automated_ids:
                raise ReviewValidationError(
                    f"Criterion ID '{item.criterion_id}' is automated and cannot be manually reviewed."
                )

    @staticmethod
    def _map_rubric_criteria(
        criteria_snapshot: Any,
    ) -> tuple[
        list[ReviewCriterionDefinitionResponse],
        dict[str, tuple[str | None, str | None]],
    ]:
        criteria: list[ReviewCriterionDefinitionResponse] = []
        meta_map: dict[str, tuple[str | None, str | None]] = {}
        if not isinstance(criteria_snapshot, list):
            return criteria, meta_map

        for item in criteria_snapshot:
            if not isinstance(item, dict):
                continue
            raw_cid = item.get("criterion_id") or item.get("id")
            if not isinstance(raw_cid, str) or not raw_cid.strip():
                continue
            cid = raw_cid.strip()
            name = str(item.get("name") or cid)
            description = str(item.get("description") or "")
            eval_type = str(item.get("eval_type") or "QUALITATIVE")
            raw_guidelines = item.get("guidelines")
            guidelines = (
                [str(g) for g in raw_guidelines if isinstance(g, str)]
                if isinstance(raw_guidelines, list)
                else []
            )
            criteria.append(
                ReviewCriterionDefinitionResponse(
                    criterion_id=cid,
                    name=name,
                    description=description,
                    eval_type=eval_type,
                    guidelines=guidelines,
                )
            )
            meta_map[cid] = (
                item.get("name") if isinstance(item.get("name"), str) else None,
                (
                    item.get("description")
                    if isinstance(item.get("description"), str)
                    else None
                ),
            )

        return criteria, meta_map

    @staticmethod
    def _extract_reviewer_instructions(rubric_metadata: Any) -> str | None:
        if not isinstance(rubric_metadata, dict):
            return None
        instructions = rubric_metadata.get("reviewer_instructions")
        return instructions if isinstance(instructions, str) else None

    @staticmethod
    def _map_automated_results(
        te: TaskEvaluation,
        criteria_meta: dict[str, tuple[str | None, str | None]],
    ) -> list[CriterionResultResponse]:
        if te.evaluation_mode != EvaluationMode.RUBRIC_SEMI_AUTOMATED:
            return []

        automated_ids = extract_automated_criterion_ids(
            list(te.rubric_criteria_snapshot or []),
            dict(te.rubric_metadata_snapshot or {}),
        )
        if not automated_ids:
            return []

        results: list[CriterionResultResponse] = []
        for ce in sorted(
            te.criterion_evaluations or [], key=lambda item: item.criterion_id
        ):
            if ce.is_final and ce.criterion_id in automated_ids:
                name, desc = criteria_meta.get(ce.criterion_id, (None, None))
                results.append(
                    CriterionResultResponse(
                        criterion_id=ce.criterion_id,
                        name=name,
                        description=desc,
                        determination=ce.determination,
                        rationale=ce.rationale,
                        observed_facts=sanitize_observed_facts(ce.observed_facts),
                        is_final=True,
                    )
                )
        return results

    @staticmethod
    def _map_manual_review(mr: ManualReview) -> ManualReviewResponse:
        return ManualReviewResponse(
            id=mr.id,
            task_evaluation_id=mr.task_evaluation_id,
            reviewer_id=mr.reviewer_id,
            revision=mr.revision,
            status=mr.status,
            candidate_feedback=mr.candidate_feedback,
            internal_notes=mr.internal_notes,
            criterion_reviews=[
                ReviewCriterionReviewResponse(
                    criterion_id=cr.criterion_id,
                    determination=cr.determination,
                    reviewer_comments=cr.reviewer_comments,
                    created_at=cr.created_at,
                    updated_at=cr.updated_at,
                )
                for cr in sorted(
                    mr.criterion_reviews or [], key=lambda c: c.criterion_id
                )
            ],
            submitted_at=mr.submitted_at,
            created_at=mr.created_at,
            updated_at=mr.updated_at,
        )
