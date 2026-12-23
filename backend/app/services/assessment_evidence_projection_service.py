import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.assessment_definition import AssessmentDefinition
from app.models.assessment_task import AssessmentTask
from app.models.candidate_skill import CandidateSkill, CandidateSkillEvidence
from app.models.competency import Competency
from app.models.evaluation import (
    CriterionDetermination,
    CriterionEvaluation,
    EvaluationRun,
    EvaluationRunStatus,
    ManualReview,
    ManualReviewStatus,
    ParticipationStatus,
    TaskEvaluation,
)
from app.models.evaluation_rubric import EvaluationMode
from app.models.evidence_item import EvidenceItem, EvidenceType
from app.models.evidence_source import (
    AccessMode,
    EvidenceSource,
    EvidenceSourceStatus,
    EvidenceSourceType,
)
from app.models.verification_result import (
    VerificationEvidence,
    VerificationOutcome,
    VerificationResult,
    VerificationType,
)
from app.repositories.candidate_skill import CandidateSkillRepository
from app.repositories.evidence_item import EvidenceItemRepository
from app.repositories.evidence_source import EvidenceSourceRepository
from app.repositories.verification_result import VerificationResultRepository
from app.workers.evaluators.manual import extract_automated_criterion_ids


class AssessmentProjectionError(Exception):
    """Raised when an evaluation run cannot be safely projected into evidence."""


@dataclass(frozen=True)
class ProjectionRunResult:
    """Summary of projecting one completed EvaluationRun into evidence records."""

    evaluation_run_id: uuid.UUID
    attempt_id: uuid.UUID
    evidence_source_id: uuid.UUID | None
    projected_task_count: int
    reused_task_count: int
    skipped_unlinked_task_count: int
    projected_item_ids: list[uuid.UUID]
    verification_result_ids: list[uuid.UUID]


class AssessmentEvidenceProjectionService:
    """
    Projects finalized COMPLETED EvaluationRuns into canonical evidence records.

    Transaction contract:
    - Participates in the caller's database transaction.
    - Flushes changes (using SAVEPOINTs around unique inserts) and NEVER commits.
    """

    PROJECTION_VERSION = "1.0"
    METHOD_VERSION = "assessment-projection-v1.0"

    def __init__(self, db: Session) -> None:
        self.db = db
        self.source_repo = EvidenceSourceRepository(db)
        self.item_repo = EvidenceItemRepository(db)
        self.verification_repo = VerificationResultRepository(db)
        self.candidate_skill_repo = CandidateSkillRepository(db)

    def _is_postgres(self) -> bool:
        bind = self.db.get_bind()
        return bind is not None and bind.dialect.name == "postgresql"

    def _lock_evaluation_run(
        self, evaluation_run_id: uuid.UUID
    ) -> EvaluationRun | None:
        stmt = (
            self.db.query(EvaluationRun)
            .filter(EvaluationRun.id == evaluation_run_id)
            .execution_options(populate_existing=True)
        )
        if self._is_postgres():
            stmt = stmt.with_for_update(of=EvaluationRun)
        return stmt.first()

    def project_completed_run(
        self, evaluation_run_id: uuid.UUID
    ) -> ProjectionRunResult:
        """
        Idempotently project a latest COMPLETED EvaluationRun into evidence records.
        """
        run = self._lock_evaluation_run(evaluation_run_id)
        if run is None:
            raise AssessmentProjectionError(
                f"EvaluationRun {evaluation_run_id} was not found."
            )
        if run.status != EvaluationRunStatus.COMPLETED:
            raise AssessmentProjectionError(
                f"EvaluationRun {evaluation_run_id} is not COMPLETED (status={run.status.value})."
            )

        max_run_number = (
            self.db.query(func.max(EvaluationRun.run_number))
            .filter(EvaluationRun.attempt_id == run.attempt_id)
            .scalar()
        )
        if max_run_number != run.run_number:
            raise AssessmentProjectionError(
                f"EvaluationRun {evaluation_run_id} (run_number={run.run_number}) is superseded by run_number={max_run_number}."
            )

        attempt = (
            self.db.query(AssessmentAttempt)
            .filter(AssessmentAttempt.id == run.attempt_id)
            .first()
        )
        if attempt is None:
            raise AssessmentProjectionError(
                f"AssessmentAttempt {run.attempt_id} was not found."
            )
        if attempt.assessment_definition_id != run.assessment_definition_id:
            raise AssessmentProjectionError(
                "EvaluationRun assessment_definition_id does not match AssessmentAttempt."
            )
        if attempt.status != AttemptStatus.EVALUATED:
            raise AssessmentProjectionError(
                f"AssessmentAttempt {attempt.id} is not EVALUATED (status={attempt.status.value})."
            )

        definition = (
            self.db.query(AssessmentDefinition)
            .filter(AssessmentDefinition.id == run.assessment_definition_id)
            .first()
        )
        if definition is None:
            raise AssessmentProjectionError(
                f"AssessmentDefinition {run.assessment_definition_id} was not found."
            )

        task_evals = (
            self.db.query(TaskEvaluation)
            .filter(TaskEvaluation.evaluation_run_id == run.id)
            .order_by(TaskEvaluation.id.asc())
            .all()
        )
        for task_eval in task_evals:
            if not task_eval.is_automated_complete or not task_eval.is_manual_complete:
                raise AssessmentProjectionError(
                    f"TaskEvaluation {task_eval.id} is incomplete inside a COMPLETED run."
                )

        task_map: dict[uuid.UUID, AssessmentTask] = {}
        competency_map: dict[uuid.UUID, Competency] = {}
        linked_task_evals: list[TaskEvaluation] = []
        skipped_unlinked_task_count = 0

        for task_eval in task_evals:
            task = (
                self.db.query(AssessmentTask)
                .filter(AssessmentTask.id == task_eval.task_id)
                .first()
            )
            if task is None:
                raise AssessmentProjectionError(
                    f"AssessmentTask {task_eval.task_id} was not found."
                )
            task_map[task_eval.id] = task
            if task.competency_id is None:
                skipped_unlinked_task_count += 1
                continue
            competency = (
                self.db.query(Competency)
                .filter(Competency.id == task.competency_id)
                .first()
            )
            if competency is None:
                raise AssessmentProjectionError(
                    f"Competency {task.competency_id} was not found."
                )
            competency_map[task_eval.id] = competency
            linked_task_evals.append(task_eval)

        if not linked_task_evals:
            return ProjectionRunResult(
                evaluation_run_id=run.id,
                attempt_id=attempt.id,
                evidence_source_id=None,
                projected_task_count=0,
                reused_task_count=0,
                skipped_unlinked_task_count=skipped_unlinked_task_count,
                projected_item_ids=[],
                verification_result_ids=[],
            )

        observed_at = run.completed_at or datetime.now(UTC)
        source = self._get_or_create_assessment_source(
            user_id=attempt.user_id,
            attempt_id=attempt.id,
            observed_at=observed_at,
        )

        projected_task_count = 0
        reused_task_count = 0
        projected_item_ids: list[uuid.UUID] = []
        verification_result_ids: list[uuid.UUID] = []

        for task_eval in linked_task_evals:
            task = task_map[task_eval.id]
            competency = competency_map[task_eval.id]
            outcome, criterion_outcomes = self._resolve_task_outcome(task_eval)

            observed_data: dict[str, Any] = {
                "projection_version": self.PROJECTION_VERSION,
                "candidate_id": str(attempt.user_id),
                "attempt_id": str(attempt.id),
                "evaluation_run_id": str(run.id),
                "run_number": run.run_number,
                "assessment_definition_id": str(definition.id),
                "assessment_identifier": definition.identifier,
                "assessment_version": definition.version,
                "assessment_type": definition.assessment_type.value,
                "task_id": str(task.id),
                "task_identifier": task.identifier,
                "task_type": task.task_type.value,
                "task_evaluation_id": str(task_eval.id),
                "competency_id": str(competency.id),
                "competency_identifier": competency.identifier,
                "competency_dimension": competency.dimension.value,
                "skill_id": str(competency.skill_id),
                "evaluation_mode": task_eval.evaluation_mode.value,
                "participation_status": task_eval.participation_status.value,
                "evaluator_version": task_eval.evaluator_version,
                "schema_version": task_eval.schema_version,
                "outcome": outcome.value,
                "criterion_determinations": criterion_outcomes,
            }
            source_locator = (
                f"nextround://evaluations/runs/{run.id}/tasks/{task_eval.id}"
            )

            description = (
                f"Assessment task evaluation ({definition.identifier} "
                f"v{definition.version}: {task.identifier})"
            )
            evidence_item, item_created = self._get_or_create_evidence_item(
                source_id=source.id,
                source_locator=source_locator,
                description=description,
                observed_data=observed_data,
                observed_at=observed_at,
            )
            verification_result = self._get_or_create_verification_result(
                source_id=source.id,
                evidence_item_id=evidence_item.id,
                outcome=outcome,
                observed_at=observed_at,
                run=run,
                task=task,
                competency=competency,
                criterion_count=len(criterion_outcomes),
            )
            self._ensure_candidate_skill_link(
                user_id=attempt.user_id,
                skill_id=competency.skill_id,
                evidence_item_id=evidence_item.id,
            )

            if item_created:
                projected_task_count += 1
            else:
                reused_task_count += 1
            projected_item_ids.append(evidence_item.id)
            verification_result_ids.append(verification_result.id)

        return ProjectionRunResult(
            evaluation_run_id=run.id,
            attempt_id=attempt.id,
            evidence_source_id=source.id,
            projected_task_count=projected_task_count,
            reused_task_count=reused_task_count,
            skipped_unlinked_task_count=skipped_unlinked_task_count,
            projected_item_ids=projected_item_ids,
            verification_result_ids=verification_result_ids,
        )

    def backfill_completed_runs(
        self, limit: int | None = None
    ) -> list[ProjectionRunResult]:
        """
        Idempotently project latest COMPLETED EvaluationRuns for EVALUATED attempts.
        """
        latest_run_subq = (
            self.db.query(
                EvaluationRun.attempt_id.label("attempt_id"),
                func.max(EvaluationRun.run_number).label("max_run_number"),
            )
            .group_by(EvaluationRun.attempt_id)
            .subquery()
        )
        stmt = (
            self.db.query(EvaluationRun.id)
            .join(
                latest_run_subq,
                (EvaluationRun.attempt_id == latest_run_subq.c.attempt_id)
                & (EvaluationRun.run_number == latest_run_subq.c.max_run_number),
            )
            .join(
                AssessmentAttempt,
                AssessmentAttempt.id == EvaluationRun.attempt_id,
            )
            .filter(
                EvaluationRun.status == EvaluationRunStatus.COMPLETED,
                AssessmentAttempt.status == AttemptStatus.EVALUATED,
            )
            .order_by(EvaluationRun.completed_at.asc(), EvaluationRun.id.asc())
        )
        if limit is not None:
            stmt = stmt.limit(limit)

        run_ids = [row[0] for row in stmt.all()]
        return [self.project_completed_run(run_id) for run_id in run_ids]

    def _get_or_create_assessment_source(
        self,
        *,
        user_id: uuid.UUID,
        attempt_id: uuid.UUID,
        observed_at: datetime,
    ) -> EvidenceSource:
        source_uri = f"nextround://assessments/attempts/{attempt_id}"
        existing = self.source_repo.get_by_user_and_uri(user_id, source_uri)
        if existing is not None:
            self._validate_assessment_source(existing, user_id)
            return existing

        new_source = EvidenceSource(
            user_id=user_id,
            source_type=EvidenceSourceType.ASSESSMENT,
            source_uri=source_uri,
            access_mode=AccessMode.INTERNAL,
            access_status=EvidenceSourceStatus.AVAILABLE,
            last_checked_at=observed_at,
        )
        try:
            with self.db.begin_nested():
                self.db.add(new_source)
                self.db.flush()
            return new_source
        except IntegrityError as exc:
            existing = self.source_repo.get_by_user_and_uri(user_id, source_uri)
            if existing is None:
                raise AssessmentProjectionError(
                    "Failed to create or retrieve assessment EvidenceSource."
                ) from exc
            self._validate_assessment_source(existing, user_id)
            return existing

    def _validate_assessment_source(
        self, source: EvidenceSource, user_id: uuid.UUID
    ) -> None:
        if source.user_id != user_id:
            raise AssessmentProjectionError("EvidenceSource user_id mismatch.")
        if source.source_type != EvidenceSourceType.ASSESSMENT:
            raise AssessmentProjectionError(
                "Existing EvidenceSource has incompatible source_type."
            )
        if source.access_mode != AccessMode.INTERNAL:
            raise AssessmentProjectionError(
                "Existing EvidenceSource has incompatible access_mode."
            )

    def _get_or_create_evidence_item(
        self,
        *,
        source_id: uuid.UUID,
        source_locator: str,
        description: str,
        observed_data: dict[str, Any],
        observed_at: datetime,
    ) -> tuple[EvidenceItem, bool]:
        existing = self.item_repo.get_by_source_and_locator(source_id, source_locator)
        if existing is not None:
            self._validate_existing_evidence_item(existing, source_id, observed_data)
            return existing, False

        new_item = EvidenceItem(
            evidence_source_id=source_id,
            evidence_type=EvidenceType.ASSESSMENT_RESULT,
            description=description,
            source_locator=source_locator,
            observed_data=observed_data,
            observed_at=observed_at,
        )
        try:
            with self.db.begin_nested():
                self.db.add(new_item)
                self.db.flush()
            return new_item, True
        except IntegrityError as exc:
            existing = self.item_repo.get_by_source_and_locator(
                source_id, source_locator
            )
            if existing is None:
                raise AssessmentProjectionError(
                    "Failed to create or retrieve assessment EvidenceItem."
                ) from exc
            self._validate_existing_evidence_item(existing, source_id, observed_data)
            return existing, False

    def _validate_existing_evidence_item(
        self,
        item: EvidenceItem,
        source_id: uuid.UUID,
        expected_observed_data: dict[str, Any],
    ) -> None:
        if item.evidence_source_id != source_id:
            raise AssessmentProjectionError(
                "Existing EvidenceItem evidence_source_id mismatch."
            )
        if item.evidence_type != EvidenceType.ASSESSMENT_RESULT:
            raise AssessmentProjectionError(
                "Existing EvidenceItem has incompatible evidence_type."
            )
        if item.observed_data != expected_observed_data:
            raise AssessmentProjectionError(
                f"Existing EvidenceItem {item.id} conflicts with projected observed_data."
            )

    def _get_or_create_verification_result(
        self,
        *,
        source_id: uuid.UUID,
        evidence_item_id: uuid.UUID,
        outcome: VerificationOutcome,
        observed_at: datetime,
        run: EvaluationRun,
        task: AssessmentTask,
        competency: Competency,
        criterion_count: int,
    ) -> VerificationResult:
        expected_explanation = (
            f"Assessment task {task.identifier} ({competency.identifier}, "
            f"{competency.dimension.value}) evaluated as {outcome.value} across "
            f"{criterion_count} criteria (run {run.run_number})."
        )
        existing = self.verification_repo.get_assessment_result_for_item(
            evidence_item_id
        )
        if existing is not None:
            if existing.evidence_source_id != source_id:
                raise AssessmentProjectionError(
                    f"Existing VerificationResult {existing.id} ownership mismatch."
                )
            if (
                existing.outcome != outcome
                or existing.method_version != self.METHOD_VERSION
                or existing.explanation != expected_explanation
            ):
                raise AssessmentProjectionError(
                    f"Existing VerificationResult {existing.id} conflicts with projected outcome."
                )
            return existing

        vr = VerificationResult(
            candidate_claim_id=None,
            evidence_source_id=source_id,
            verification_type=VerificationType.ASSESSMENT,
            outcome=outcome,
            method_version=self.METHOD_VERSION,
            explanation=expected_explanation,
            checked_at=observed_at,
        )
        self.db.add(vr)
        self.db.flush()

        link = VerificationEvidence(
            verification_result_id=vr.id,
            evidence_item_id=evidence_item_id,
        )
        self.db.add(link)
        self.db.flush()
        return vr

    def _ensure_candidate_skill_link(
        self,
        *,
        user_id: uuid.UUID,
        skill_id: uuid.UUID,
        evidence_item_id: uuid.UUID,
    ) -> None:
        candidate_skill = self.candidate_skill_repo.get_by_user_and_skill(
            user_id, skill_id
        )
        if candidate_skill is None:
            candidate_skill = CandidateSkill(user_id=user_id, skill_id=skill_id)
            try:
                with self.db.begin_nested():
                    self.db.add(candidate_skill)
                    self.db.flush()
            except IntegrityError as exc:
                candidate_skill = self.candidate_skill_repo.get_by_user_and_skill(
                    user_id, skill_id
                )
                if candidate_skill is None:
                    raise AssessmentProjectionError(
                        "Failed to create or retrieve CandidateSkill."
                    ) from exc

        if candidate_skill.user_id != user_id:
            raise AssessmentProjectionError("CandidateSkill user_id mismatch.")

        existing_link = self.candidate_skill_repo.get_evidence_link(
            candidate_skill.id, item_id=evidence_item_id
        )
        if existing_link is not None:
            return

        new_link = CandidateSkillEvidence(
            candidate_skill_id=candidate_skill.id,
            evidence_item_id=evidence_item_id,
        )
        try:
            with self.db.begin_nested():
                self.db.add(new_link)
                self.db.flush()
        except IntegrityError as exc:
            existing_link = self.candidate_skill_repo.get_evidence_link(
                candidate_skill.id, item_id=evidence_item_id
            )
            if existing_link is None:
                raise AssessmentProjectionError(
                    "Failed to create CandidateSkillEvidence link."
                ) from exc

    def _resolve_task_outcome(
        self, task_eval: TaskEvaluation
    ) -> tuple[VerificationOutcome, list[dict[str, str]]]:
        rubric_criteria = task_eval.rubric_criteria_snapshot
        rubric_metadata = task_eval.rubric_metadata_snapshot
        if not isinstance(rubric_criteria, list) or not isinstance(
            rubric_metadata, dict
        ):
            raise AssessmentProjectionError(
                f"TaskEvaluation {task_eval.id} has malformed rubric snapshots."
            )

        expected_criterion_ids: list[str] = []
        seen_ids: set[str] = set()
        for item in rubric_criteria:
            raw_cid = (
                (item.get("criterion_id") or item.get("id"))
                if isinstance(item, dict)
                else None
            )
            if not raw_cid:
                raise AssessmentProjectionError(
                    f"TaskEvaluation {task_eval.id} has malformed criterion entry in snapshot."
                )
            cid = str(raw_cid)
            if cid in seen_ids:
                raise AssessmentProjectionError(
                    f"TaskEvaluation {task_eval.id} has duplicate criterion_id '{cid}' in snapshot."
                )
            seen_ids.add(cid)
            expected_criterion_ids.append(cid)

        automated_ids = extract_automated_criterion_ids(
            rubric_criteria, rubric_metadata
        )

        auto_rows = (
            self.db.query(CriterionEvaluation)
            .filter(
                CriterionEvaluation.task_evaluation_id == task_eval.id,
                CriterionEvaluation.is_final.is_(True),
            )
            .all()
        )
        auto_by_id = {row.criterion_id: row for row in auto_rows}

        latest_submitted_review = (
            self.db.query(ManualReview)
            .filter(
                ManualReview.task_evaluation_id == task_eval.id,
                ManualReview.status == ManualReviewStatus.SUBMITTED,
            )
            .order_by(ManualReview.revision.desc())
            .first()
        )
        manual_by_id = (
            {cr.criterion_id: cr for cr in latest_submitted_review.criterion_reviews}
            if latest_submitted_review is not None
            else {}
        )

        criterion_outcomes: list[dict[str, str]] = []

        if task_eval.evaluation_mode == EvaluationMode.AUTOMATED:
            if (
                task_eval.participation_status == ParticipationStatus.UNATTEMPTED
                and not auto_by_id
            ):
                return VerificationOutcome.INCONCLUSIVE, []
            if not expected_criterion_ids:
                raise AssessmentProjectionError(
                    f"AUTOMATED TaskEvaluation {task_eval.id} has zero rubric criteria."
                )
            for cid in expected_criterion_ids:
                auto_row = auto_by_id.get(cid)
                if auto_row is None:
                    raise AssessmentProjectionError(
                        f"AUTOMATED TaskEvaluation {task_eval.id} is missing finalized CriterionEvaluation for '{cid}'."
                    )
                criterion_outcomes.append(
                    {
                        "criterion_id": cid,
                        "source": "AUTOMATED",
                        "determination": auto_row.determination.value,
                    }
                )

        elif task_eval.evaluation_mode == EvaluationMode.RUBRIC_MANUAL:
            if latest_submitted_review is None:
                raise AssessmentProjectionError(
                    f"RUBRIC_MANUAL TaskEvaluation {task_eval.id} is missing a SUBMITTED ManualReview."
                )
            for cid in expected_criterion_ids:
                manual_row = manual_by_id.get(cid)
                if manual_row is None:
                    raise AssessmentProjectionError(
                        f"RUBRIC_MANUAL TaskEvaluation {task_eval.id} is missing manual determination for '{cid}'."
                    )
                criterion_outcomes.append(
                    {
                        "criterion_id": cid,
                        "source": "MANUAL",
                        "determination": manual_row.determination.value,
                    }
                )

        elif task_eval.evaluation_mode == EvaluationMode.RUBRIC_SEMI_AUTOMATED:
            manual_expected_ids = [
                cid for cid in expected_criterion_ids if cid not in automated_ids
            ]
            if manual_expected_ids and latest_submitted_review is None:
                raise AssessmentProjectionError(
                    f"RUBRIC_SEMI_AUTOMATED TaskEvaluation {task_eval.id} is missing a SUBMITTED ManualReview."
                )
            for cid in expected_criterion_ids:
                if cid in automated_ids:
                    if (
                        task_eval.participation_status
                        == ParticipationStatus.UNATTEMPTED
                        and cid not in auto_by_id
                    ):
                        continue
                    auto_row = auto_by_id.get(cid)
                    if auto_row is None:
                        raise AssessmentProjectionError(
                            f"RUBRIC_SEMI_AUTOMATED TaskEvaluation {task_eval.id} is missing automated CriterionEvaluation for '{cid}'."
                        )
                    criterion_outcomes.append(
                        {
                            "criterion_id": cid,
                            "source": "AUTOMATED",
                            "determination": auto_row.determination.value,
                        }
                    )
                else:
                    manual_row = manual_by_id.get(cid)
                    if manual_row is None:
                        raise AssessmentProjectionError(
                            f"RUBRIC_SEMI_AUTOMATED TaskEvaluation {task_eval.id} is missing manual determination for '{cid}'."
                        )
                    criterion_outcomes.append(
                        {
                            "criterion_id": cid,
                            "source": "MANUAL",
                            "determination": manual_row.determination.value,
                        }
                    )

        else:
            raise AssessmentProjectionError(
                f"Unsupported evaluation_mode: {task_eval.evaluation_mode}"
            )

        if task_eval.participation_status == ParticipationStatus.UNATTEMPTED:
            return VerificationOutcome.INCONCLUSIVE, criterion_outcomes

        outcome = self._aggregate_determinations(
            [
                CriterionDetermination(entry["determination"])
                for entry in criterion_outcomes
            ]
        )
        return outcome, criterion_outcomes

    @staticmethod
    def _aggregate_determinations(
        determinations: list[CriterionDetermination],
    ) -> VerificationOutcome:
        if not determinations:
            return VerificationOutcome.INCONCLUSIVE

        det_set = set(determinations)
        non_evaluable = {
            CriterionDetermination.NOT_EVALUATED,
            CriterionDetermination.NOT_APPLICABLE,
        }
        if det_set.issubset(non_evaluable):
            return VerificationOutcome.INCONCLUSIVE

        if det_set == {CriterionDetermination.MET}:
            return VerificationOutcome.SUPPORTED

        if (
            CriterionDetermination.NOT_MET in det_set
            and CriterionDetermination.MET not in det_set
            and CriterionDetermination.PARTIALLY_MET not in det_set
            and CriterionDetermination.INCONCLUSIVE not in det_set
        ):
            return VerificationOutcome.CONTRADICTED

        return VerificationOutcome.INCONCLUSIVE
