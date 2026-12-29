import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.learning_content import LearningDifficulty
from app.models.practice import (
    PracticeAttempt,
    PracticeAttemptStatus,
    PracticeEvaluation,
    PracticeItem,
    PracticeOutcome,
    PracticeQuestionType,
    PracticeSession,
    PracticeSessionItem,
    PracticeSessionStatus,
)
from app.models.taxonomy import (
    DisciplineSubject,
    EngineeringDiscipline,
    LearningObjective,
    Subject,
    Topic,
)
from app.repositories.practice import (
    PracticeAttemptRepository,
    PracticeEvaluationRepository,
    PracticeItemRepository,
    PracticeSessionItemRepository,
    PracticeSessionRepository,
)
from app.schemas.learning_content import validate_safe_text
from app.schemas.task_submission import calculate_payload_bytes, canonical_json_dumps
from app.services.evaluators.contracts import (
    EvaluatorConfigError,
    PracticeEvaluationResult,
    SubmissionContractError,
    project_candidate_feedback,
)
from app.services.evaluators.mcq import evaluate_mcq_practice
from app.services.evaluators.numerical import evaluate_numerical_practice
from app.services.evaluators.self_assessed import evaluate_self_assessed_practice

MAX_SESSION_ITEMS = 50
MAX_PRACTICE_SUBMISSION_BYTES = 16 * 1024  # 16 KB
MAX_IDEMPOTENCY_KEY_LENGTH = 100


# ==============================================================================
# Domain Exceptions
# ==============================================================================


class PracticeServiceError(Exception):
    """Base exception for PracticeService operations."""


class PracticeItemNotFoundError(PracticeServiceError):
    """Raised when a practice item is missing, unpublished, or on inactive taxonomy."""


class PracticeTaxonomyError(PracticeServiceError):
    """Raised when taxonomy filters or context are invalid or incompatible."""


class PracticeEmptySelectionError(PracticeServiceError):
    """Raised when session initialization selects zero eligible practice items."""


class PracticeSessionNotFoundError(PracticeServiceError):
    """Raised when a session does not exist or is not owned by the candidate."""


class PracticeSessionStateError(PracticeServiceError):
    """Raised when a session lifecycle operation or submission violates state rules."""


class PracticeItemNotPinnedError(PracticeServiceError):
    """Raised when attempting an item not pinned to the target practice session."""


class PracticeSubmissionValidationError(PracticeServiceError):
    """Raised when a candidate submission payload or key violates contract rules."""


class PracticePayloadTooLargeError(PracticeServiceError):
    """Raised when a submission payload exceeds maximum allowed UTF-8 bytes."""


class PracticeIdempotencyConflictError(PracticeServiceError):
    """Raised when an idempotency key is reused with a different canonical payload."""


# ==============================================================================
# Candidate-Safe Domain Views (Never expose evaluator_config)
# ==============================================================================


@dataclass(frozen=True)
class PracticeItemView:
    """Candidate-safe projection of an immutable PracticeItem."""

    id: uuid.UUID
    identifier: str
    version: int
    topic_id: uuid.UUID
    learning_objective_id: uuid.UUID | None
    question_type: PracticeQuestionType
    title: str
    prompt_markdown: str
    hint_markdown: str | None
    difficulty: LearningDifficulty
    estimated_minutes: int | None
    candidate_payload: dict[str, Any]


@dataclass(frozen=True)
class PracticeSessionItemView:
    """Candidate-safe pinned item within a PracticeSession."""

    id: uuid.UUID
    order_index: int
    item: PracticeItemView


@dataclass(frozen=True)
class PracticeEvaluationView:
    """Candidate-safe evaluation outcome for a PracticeAttempt."""

    id: uuid.UUID
    attempt_id: uuid.UUID
    outcome: PracticeOutcome
    is_objectively_evaluable: bool
    counts_toward_practice_accuracy: bool
    evaluator_version: str
    feedback_summary: str
    feedback_details: dict[str, Any]
    evaluated_at: datetime


@dataclass(frozen=True)
class PracticeAttemptView:
    """Candidate-safe practice attempt with its synchronous evaluation."""

    id: uuid.UUID
    session_id: uuid.UUID
    practice_item_id: uuid.UUID
    attempt_number: int
    status: PracticeAttemptStatus
    response_payload: dict[str, Any]
    idempotency_key: str | None
    submitted_at: datetime
    evaluation: PracticeEvaluationView


@dataclass(frozen=True)
class PracticeSessionView:
    """Candidate-safe PracticeSession with pinned items and attempts."""

    id: uuid.UUID
    user_id: uuid.UUID
    discipline_id: uuid.UUID | None
    subject_id: uuid.UUID | None
    topic_id: uuid.UUID | None
    learning_objective_id: uuid.UUID | None
    status: PracticeSessionStatus
    title: str | None
    started_at: datetime
    completed_at: datetime | None
    abandoned_at: datetime | None
    created_at: datetime
    updated_at: datetime
    items: list[PracticeSessionItemView]
    attempts: list[PracticeAttemptView]


@dataclass(frozen=True)
class PracticeSubmissionResult:
    """Result of submitting a practice attempt, indicating idempotent replay."""

    attempt: PracticeAttemptView
    idempotent_replay: bool


# ==============================================================================
# Service Implementation
# ==============================================================================


class PracticeService:
    """
    Domain service orchestrating PracticeSession initialization, lifecycle,
    and synchronous deterministic PracticeAttempt evaluation.

    Invariants:
    - Service owns all transaction boundaries (commit/rollback).
    - Lock order: PracticeSession row first (FOR UPDATE on PostgreSQL), then dependents.
    - Completely isolated from formal assessments, EvidenceItems, VerificationResults,
      CandidateSkills, and CandidateTargets.
    - Never exposes private evaluator_config or unrevealed explanations.
    """

    def __init__(self, db: Session):
        self.db = db
        self.item_repo = PracticeItemRepository(db)
        self.session_repo = PracticeSessionRepository(db)
        self.session_item_repo = PracticeSessionItemRepository(db)
        self.attempt_repo = PracticeAttemptRepository(db)
        self.evaluation_repo = PracticeEvaluationRepository(db)

    # ==========================================================================
    # Discovery
    # ==========================================================================

    def list_published_items(
        self,
        *,
        discipline_id: uuid.UUID | None = None,
        subject_id: uuid.UUID | None = None,
        topic_id: uuid.UUID | None = None,
        learning_objective_id: uuid.UUID | None = None,
        question_type: PracticeQuestionType | None = None,
        difficulty: LearningDifficulty | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[PracticeItemView], int]:
        """List eligible latest PUBLISHED practice items with candidate-safe views."""
        self._validate_taxonomy_context(
            discipline_id=discipline_id,
            subject_id=subject_id,
            topic_id=topic_id,
            learning_objective_id=learning_objective_id,
        )
        items, total = self.item_repo.list_eligible_published_paginated(
            discipline_id=discipline_id,
            subject_id=subject_id,
            topic_id=topic_id,
            learning_objective_id=learning_objective_id,
            question_type=question_type,
            difficulty=difficulty,
            limit=limit,
            offset=offset,
        )
        return [self._to_item_view(item) for item in items], total

    # ==========================================================================
    # Session Initialization
    # ==========================================================================

    def initialize_session(
        self,
        user_id: uuid.UUID,
        *,
        practice_item_ids: Sequence[uuid.UUID] | None = None,
        discipline_id: uuid.UUID | None = None,
        subject_id: uuid.UUID | None = None,
        topic_id: uuid.UUID | None = None,
        learning_objective_id: uuid.UUID | None = None,
        skill_id: uuid.UUID | None = None,
        question_type: PracticeQuestionType | None = None,
        difficulty: LearningDifficulty | None = None,
        title: str | None = None,
        limit: int = 10,
    ) -> PracticeSessionView:
        """
        Initialize an ACTIVE PracticeSession and pin immutable PUBLISHED PracticeItem
        versions atomically in a single transaction. Does not require CandidateTarget.
        """
        cleaned_title: str | None = None
        if title is not None:
            try:
                cleaned_title = validate_safe_text(
                    title, field_name="title", allow_newlines=False, max_utf8_bytes=255
                )
            except ValueError as exc:
                raise PracticeSubmissionValidationError(str(exc)) from exc

        if limit < 1 or limit > MAX_SESSION_ITEMS:
            raise PracticeSubmissionValidationError(
                f"limit must be between 1 and {MAX_SESSION_ITEMS}."
            )

        self._validate_taxonomy_context(
            discipline_id=discipline_id,
            subject_id=subject_id,
            topic_id=topic_id,
            learning_objective_id=learning_objective_id,
        )

        selected_items: list[PracticeItem]
        if practice_item_ids is not None:
            if len(practice_item_ids) == 0:
                raise PracticeEmptySelectionError("practice_item_ids cannot be empty.")
            if len(practice_item_ids) > MAX_SESSION_ITEMS:
                raise PracticeSubmissionValidationError(
                    f"Cannot pin more than {MAX_SESSION_ITEMS} items in a single session."
                )
            if len(set(practice_item_ids)) != len(practice_item_ids):
                raise PracticeSubmissionValidationError(
                    "Duplicate practice_item_ids are not allowed."
                )

            selected_items = self.item_repo.get_published_by_ids_ordered(
                practice_item_ids
            )
            if len(selected_items) != len(practice_item_ids):
                raise PracticeItemNotFoundError(
                    "One or more requested practice items were not found or are not published."
                )

            self._validate_items_against_context(
                selected_items,
                discipline_id=discipline_id,
                subject_id=subject_id,
                topic_id=topic_id,
                learning_objective_id=learning_objective_id,
            )
        else:
            selected_items = self.item_repo.list_eligible_published(
                discipline_id=discipline_id,
                subject_id=subject_id,
                topic_id=topic_id,
                learning_objective_id=learning_objective_id,
                skill_id=skill_id,
                question_type=question_type,
                difficulty=difficulty,
                limit=limit,
            )
            if not selected_items:
                raise PracticeEmptySelectionError(
                    "No eligible published practice items matched the requested filters."
                )

        now = datetime.now(UTC)
        session = PracticeSession(
            user_id=user_id,
            discipline_id=discipline_id,
            subject_id=subject_id,
            topic_id=topic_id,
            learning_objective_id=learning_objective_id,
            status=PracticeSessionStatus.ACTIVE,
            title=cleaned_title,
            started_at=now,
            created_at=now,
            updated_at=now,
        )
        try:
            self.session_repo.add_session(session)
            session_items = [
                PracticeSessionItem(
                    session_id=session.id,
                    practice_item_id=item.id,
                    order_index=idx,
                    created_at=now,
                )
                for idx, item in enumerate(selected_items)
            ]
            self.session_item_repo.add_all(session_items)
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        reloaded = self.session_repo.get_candidate_session(session.id, user_id)
        assert reloaded is not None
        return self._to_session_view(reloaded)

    # ==========================================================================
    # Session Read & Lifecycle
    # ==========================================================================

    def get_session(
        self, user_id: uuid.UUID, session_id: uuid.UUID
    ) -> PracticeSessionView:
        session = self.session_repo.get_candidate_session(session_id, user_id)
        if session is None:
            raise PracticeSessionNotFoundError(
                f"Practice session '{session_id}' was not found."
            )
        return self._to_session_view(session)

    def list_sessions(
        self,
        user_id: uuid.UUID,
        *,
        status: PracticeSessionStatus | None = None,
        topic_id: uuid.UUID | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[PracticeSessionView], int]:
        sessions, total = self.session_repo.list_candidate_sessions(
            user_id,
            status=status,
            topic_id=topic_id,
            limit=limit,
            offset=offset,
        )
        views = []
        for s in sessions:
            detailed = self.session_repo.get_candidate_session(s.id, user_id)
            if detailed is not None:
                views.append(self._to_session_view(detailed))
        return views, total

    def complete_session(
        self, user_id: uuid.UUID, session_id: uuid.UUID
    ) -> PracticeSessionView:
        """
        Explicitly completes an ACTIVE session. Idempotent if already COMPLETED.
        Raises PracticeSessionStateError if ABANDONED.
        """
        try:
            session = self.session_repo.get_candidate_session(
                session_id, user_id, for_update=True
            )
            if session is None:
                raise PracticeSessionNotFoundError(
                    f"Practice session '{session_id}' was not found."
                )
            if session.status == PracticeSessionStatus.COMPLETED:
                self.db.rollback()
                return self._to_session_view(session)
            if session.status == PracticeSessionStatus.ABANDONED:
                raise PracticeSessionStateError(
                    "Cannot complete a practice session that has been abandoned."
                )

            now = datetime.now(UTC)
            self.session_repo.update_lifecycle(
                session,
                status=PracticeSessionStatus.COMPLETED,
                completed_at=now,
                updated_at=now,
            )
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        reloaded = self.session_repo.get_candidate_session(session_id, user_id)
        assert reloaded is not None
        return self._to_session_view(reloaded)

    def abandon_session(
        self, user_id: uuid.UUID, session_id: uuid.UUID
    ) -> PracticeSessionView:
        """
        Explicitly abandons an ACTIVE session. Idempotent if already ABANDONED.
        Raises PracticeSessionStateError if COMPLETED.
        """
        try:
            session = self.session_repo.get_candidate_session(
                session_id, user_id, for_update=True
            )
            if session is None:
                raise PracticeSessionNotFoundError(
                    f"Practice session '{session_id}' was not found."
                )
            if session.status == PracticeSessionStatus.ABANDONED:
                self.db.rollback()
                return self._to_session_view(session)
            if session.status == PracticeSessionStatus.COMPLETED:
                raise PracticeSessionStateError(
                    "Cannot abandon a practice session that has already been completed."
                )

            now = datetime.now(UTC)
            self.session_repo.update_lifecycle(
                session,
                status=PracticeSessionStatus.ABANDONED,
                abandoned_at=now,
                updated_at=now,
            )
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        reloaded = self.session_repo.get_candidate_session(session_id, user_id)
        assert reloaded is not None
        return self._to_session_view(reloaded)

    # ==========================================================================
    # Synchronous Attempt Submission & Evaluation
    # ==========================================================================

    def submit_attempt(
        self,
        user_id: uuid.UUID,
        session_id: uuid.UUID,
        practice_item_id: uuid.UUID,
        response_payload: Any,
        *,
        idempotency_key: str | None = None,
    ) -> PracticeSubmissionResult:
        """
        Submits and synchronously evaluates a candidate response for a pinned item
        inside an ACTIVE session. Acquires parent PracticeSession lock first.
        """
        cleaned_key = self._validate_idempotency_key(idempotency_key)
        canonical_payload_str, validated_payload = self._validate_raw_payload(
            response_payload
        )

        try:
            # 1. Lock parent PracticeSession first (universal lock order)
            session = self.session_repo.get_candidate_session(
                session_id, user_id, for_update=True, include_details=False
            )
            if session is None:
                raise PracticeSessionNotFoundError(
                    f"Practice session '{session_id}' was not found."
                )
            if session.status != PracticeSessionStatus.ACTIVE:
                raise PracticeSessionStateError(
                    f"Cannot submit attempt to session with status '{session.status.value}'."
                )

            # 2. Verify item is pinned to this session
            pinned = self.session_item_repo.get_pinned_item(
                session_id, practice_item_id
            )
            if pinned is None:
                raise PracticeItemNotPinnedError(
                    f"Practice item '{practice_item_id}' is not pinned to session '{session_id}'."
                )
            item = pinned.practice_item

            # 3. Idempotency check under locked session
            if cleaned_key is not None:
                existing = self.attempt_repo.get_by_idempotency_key(
                    session_id, practice_item_id, cleaned_key
                )
                if existing is not None:
                    existing_canonical = canonical_json_dumps(existing.response_payload)
                    if existing_canonical != canonical_payload_str:
                        raise PracticeIdempotencyConflictError(
                            "Idempotency key was already used with a different response payload."
                        )
                    self.db.rollback()
                    return PracticeSubmissionResult(
                        attempt=self._to_attempt_view(existing),
                        idempotent_replay=True,
                    )

            # 4. Synchronous deterministic evaluation via Stage 1 kernels
            eval_result = self._evaluate_item(item, validated_payload)

            # 5. Allocate sequential attempt_number under locked session & persist atomically
            next_attempt_no = self.attempt_repo.get_next_attempt_number(
                session_id, practice_item_id
            )
            now = datetime.now(UTC)

            attempt = PracticeAttempt(
                session_id=session_id,
                user_id=user_id,
                practice_item_id=practice_item_id,
                attempt_number=next_attempt_no,
                status=PracticeAttemptStatus.EVALUATED,
                response_payload=validated_payload,
                idempotency_key=cleaned_key,
                submitted_at=now,
                created_at=now,
                updated_at=now,
            )
            self.attempt_repo.add_attempt(attempt)

            evaluation = PracticeEvaluation(
                attempt_id=attempt.id,
                outcome=PracticeOutcome(eval_result.outcome.value),
                is_objectively_evaluable=eval_result.is_objectively_evaluable,
                counts_toward_practice_accuracy=eval_result.counts_toward_practice_accuracy,
                evaluator_version=eval_result.evaluator_version,
                feedback_summary=eval_result.feedback_summary,
                feedback_details=project_candidate_feedback(eval_result),
                evaluated_at=now,
            )
            self.evaluation_repo.add_evaluation(evaluation)

            self.db.commit()
            self.db.refresh(attempt)
            return PracticeSubmissionResult(
                attempt=self._to_attempt_view(attempt),
                idempotent_replay=False,
            )
        except IntegrityError as exc:
            self.db.rollback()
            if cleaned_key is not None:
                # Re-verify session ownership and idempotency record safely
                owned = self.session_repo.get_candidate_session(
                    session_id, user_id, for_update=False, include_details=False
                )
                if owned is not None:
                    existing = self.attempt_repo.get_by_idempotency_key(
                        session_id, practice_item_id, cleaned_key
                    )
                    if existing is not None:
                        if (
                            canonical_json_dumps(existing.response_payload)
                            != canonical_payload_str
                        ):
                            raise PracticeIdempotencyConflictError(
                                "Idempotency key was already used with a different response payload."
                            ) from exc
                        return PracticeSubmissionResult(
                            attempt=self._to_attempt_view(existing),
                            idempotent_replay=True,
                        )
            raise PracticeServiceError(
                "Could not persist practice attempt due to a database integrity conflict."
            ) from exc
        except Exception:
            self.db.rollback()
            raise

    # ==========================================================================
    # Internal Helpers
    # ==========================================================================

    def _validate_idempotency_key(self, raw_key: str | None) -> str | None:
        if raw_key is None:
            return None
        if not isinstance(raw_key, str):
            raise PracticeSubmissionValidationError("idempotency_key must be a string.")
        cleaned = raw_key.strip()
        if not cleaned:
            raise PracticeSubmissionValidationError(
                "idempotency_key cannot be empty or whitespace."
            )
        if len(cleaned) > MAX_IDEMPOTENCY_KEY_LENGTH:
            raise PracticeSubmissionValidationError(
                f"idempotency_key exceeds maximum length of {MAX_IDEMPOTENCY_KEY_LENGTH} characters."
            )
        return cleaned

    def _validate_raw_payload(self, raw_payload: Any) -> tuple[str, dict[str, Any]]:
        if not isinstance(raw_payload, dict):
            raise PracticeSubmissionValidationError(
                "response_payload must be a JSON object (dictionary)."
            )
        try:
            canonical = canonical_json_dumps(raw_payload)
        except (TypeError, ValueError) as exc:
            raise PracticeSubmissionValidationError(
                f"response_payload is not strictly JSON compliant: {exc}"
            ) from exc

        byte_size = calculate_payload_bytes(raw_payload)
        if byte_size > MAX_PRACTICE_SUBMISSION_BYTES:
            raise PracticePayloadTooLargeError(
                f"response_payload size ({byte_size} bytes) exceeds maximum allowed ({MAX_PRACTICE_SUBMISSION_BYTES} bytes)."
            )
        return canonical, raw_payload

    def _evaluate_item(
        self, item: PracticeItem, response_payload: dict[str, Any]
    ) -> PracticeEvaluationResult:
        try:
            if item.question_type == PracticeQuestionType.MCQ:
                return evaluate_mcq_practice(
                    candidate_payload=item.candidate_payload,
                    evaluator_config=item.evaluator_config,
                    submission_payload=response_payload,
                    explanation_markdown=item.explanation_markdown,
                    item_identifier=item.identifier,
                )
            if item.question_type == PracticeQuestionType.NUMERICAL:
                return evaluate_numerical_practice(
                    candidate_payload=item.candidate_payload,
                    evaluator_config=item.evaluator_config,
                    submission_payload=response_payload,
                    explanation_markdown=item.explanation_markdown,
                    item_identifier=item.identifier,
                )
            if item.question_type == PracticeQuestionType.SELF_ASSESSED:
                return evaluate_self_assessed_practice(
                    candidate_payload=item.candidate_payload,
                    evaluator_config=item.evaluator_config,
                    submission_payload=response_payload,
                    item_identifier=item.identifier,
                )
            raise PracticeServiceError(
                f"Unsupported practice question type '{item.question_type}'."
            )
        except SubmissionContractError as exc:
            msg = str(exc)
            if "exceeds maximum" in msg:
                raise PracticePayloadTooLargeError(msg) from exc
            raise PracticeSubmissionValidationError(msg) from exc
        except EvaluatorConfigError as exc:
            # Never expose private evaluator_config details in service-facing errors
            raise PracticeServiceError(
                "Practice item evaluation configuration is invalid."
            ) from exc

    def _validate_taxonomy_context(
        self,
        *,
        discipline_id: uuid.UUID | None,
        subject_id: uuid.UUID | None,
        topic_id: uuid.UUID | None,
        learning_objective_id: uuid.UUID | None,
    ) -> None:
        if discipline_id is not None:
            disc = self.db.get(EngineeringDiscipline, discipline_id)
            if disc is None or not disc.is_active:
                raise PracticeTaxonomyError(
                    f"Active discipline '{discipline_id}' was not found."
                )

        if subject_id is not None:
            subj = self.db.get(Subject, subject_id)
            if subj is None or not subj.is_active:
                raise PracticeTaxonomyError(
                    f"Active subject '{subject_id}' was not found."
                )
            if discipline_id is not None:
                link = self.db.execute(
                    select(DisciplineSubject).where(
                        DisciplineSubject.discipline_id == discipline_id,
                        DisciplineSubject.subject_id == subject_id,
                    )
                ).scalar_one_or_none()
                if link is None:
                    raise PracticeTaxonomyError(
                        f"Subject '{subject_id}' does not belong to discipline '{discipline_id}'."
                    )

        topic: Topic | None = None
        if topic_id is not None:
            topic = self.db.get(Topic, topic_id)
            if topic is None or not topic.is_active:
                raise PracticeTaxonomyError(f"Active topic '{topic_id}' was not found.")
            topic_subj = self.db.get(Subject, topic.subject_id)
            if topic_subj is None or not topic_subj.is_active:
                raise PracticeTaxonomyError(
                    f"Topic '{topic_id}' belongs to an inactive subject."
                )
            if subject_id is not None and topic.subject_id != subject_id:
                raise PracticeTaxonomyError(
                    f"Topic '{topic_id}' does not belong to subject '{subject_id}'."
                )
            if discipline_id is not None and subject_id is None:
                link = self.db.execute(
                    select(DisciplineSubject).where(
                        DisciplineSubject.discipline_id == discipline_id,
                        DisciplineSubject.subject_id == topic.subject_id,
                    )
                ).scalar_one_or_none()
                if link is None:
                    raise PracticeTaxonomyError(
                        f"Topic '{topic_id}' does not belong to discipline '{discipline_id}'."
                    )

        if learning_objective_id is not None:
            lo = self.db.get(LearningObjective, learning_objective_id)
            if lo is None or not lo.is_active:
                raise PracticeTaxonomyError(
                    f"Active learning objective '{learning_objective_id}' was not found."
                )
            if topic_id is not None and lo.topic_id != topic_id:
                raise PracticeTaxonomyError(
                    f"Learning objective '{learning_objective_id}' does not belong to topic '{topic_id}'."
                )
            lo_topic = self.db.get(Topic, lo.topic_id)
            if lo_topic is None or not lo_topic.is_active:
                raise PracticeTaxonomyError(
                    f"Learning objective '{learning_objective_id}' belongs to an inactive topic."
                )
            lo_subj = self.db.get(Subject, lo_topic.subject_id)
            if lo_subj is None or not lo_subj.is_active:
                raise PracticeTaxonomyError(
                    f"Learning objective '{learning_objective_id}' belongs to an inactive subject."
                )
            if subject_id is not None and lo_topic.subject_id != subject_id:
                raise PracticeTaxonomyError(
                    f"Learning objective '{learning_objective_id}' does not belong to subject '{subject_id}'."
                )
            if discipline_id is not None:
                link = self.db.execute(
                    select(DisciplineSubject).where(
                        DisciplineSubject.discipline_id == discipline_id,
                        DisciplineSubject.subject_id == lo_topic.subject_id,
                    )
                ).scalar_one_or_none()
                if link is None:
                    raise PracticeTaxonomyError(
                        f"Learning objective '{learning_objective_id}' does not belong to discipline '{discipline_id}'."
                    )

    def _validate_items_against_context(
        self,
        items: Sequence[PracticeItem],
        *,
        discipline_id: uuid.UUID | None,
        subject_id: uuid.UUID | None,
        topic_id: uuid.UUID | None,
        learning_objective_id: uuid.UUID | None,
    ) -> None:
        allowed_subject_ids: set[uuid.UUID] | None = None
        if discipline_id is not None:
            rows = (
                self.db.execute(
                    select(DisciplineSubject.subject_id).where(
                        DisciplineSubject.discipline_id == discipline_id
                    )
                )
                .scalars()
                .all()
            )
            allowed_subject_ids = set(rows)

        for item in items:
            if topic_id is not None and item.topic_id != topic_id:
                raise PracticeTaxonomyError(
                    f"Practice item '{item.id}' does not belong to topic '{topic_id}'."
                )
            if (
                learning_objective_id is not None
                and item.learning_objective_id != learning_objective_id
            ):
                raise PracticeTaxonomyError(
                    f"Practice item '{item.id}' does not belong to learning objective '{learning_objective_id}'."
                )
            if subject_id is not None and item.topic.subject_id != subject_id:
                raise PracticeTaxonomyError(
                    f"Practice item '{item.id}' does not belong to subject '{subject_id}'."
                )
            if (
                allowed_subject_ids is not None
                and item.topic.subject_id not in allowed_subject_ids
            ):
                raise PracticeTaxonomyError(
                    f"Practice item '{item.id}' does not belong to discipline '{discipline_id}'."
                )

    # ==========================================================================
    # Safe Projections
    # ==========================================================================

    @staticmethod
    def _to_item_view(item: PracticeItem) -> PracticeItemView:
        return PracticeItemView(
            id=item.id,
            identifier=item.identifier,
            version=item.version,
            topic_id=item.topic_id,
            learning_objective_id=item.learning_objective_id,
            question_type=item.question_type,
            title=item.title,
            prompt_markdown=item.prompt_markdown,
            hint_markdown=item.hint_markdown,
            difficulty=item.difficulty,
            estimated_minutes=item.estimated_minutes,
            candidate_payload=dict(item.candidate_payload),
        )

    @staticmethod
    def _to_evaluation_view(ev: PracticeEvaluation) -> PracticeEvaluationView:
        return PracticeEvaluationView(
            id=ev.id,
            attempt_id=ev.attempt_id,
            outcome=ev.outcome,
            is_objectively_evaluable=ev.is_objectively_evaluable,
            counts_toward_practice_accuracy=ev.counts_toward_practice_accuracy,
            evaluator_version=ev.evaluator_version,
            feedback_summary=ev.feedback_summary,
            feedback_details=dict(ev.feedback_details),
            evaluated_at=ev.evaluated_at,
        )

    def _to_attempt_view(self, attempt: PracticeAttempt) -> PracticeAttemptView:
        assert attempt.evaluation is not None
        return PracticeAttemptView(
            id=attempt.id,
            session_id=attempt.session_id,
            practice_item_id=attempt.practice_item_id,
            attempt_number=attempt.attempt_number,
            status=attempt.status,
            response_payload=dict(attempt.response_payload),
            idempotency_key=attempt.idempotency_key,
            submitted_at=attempt.submitted_at,
            evaluation=self._to_evaluation_view(attempt.evaluation),
        )

    def _to_session_view(self, session: PracticeSession) -> PracticeSessionView:
        ordered_items = sorted(session.session_items, key=lambda si: si.order_index)
        ordered_attempts = sorted(
            session.attempts,
            key=lambda a: (a.submitted_at, a.attempt_number, str(a.id)),
        )
        return PracticeSessionView(
            id=session.id,
            user_id=session.user_id,
            discipline_id=session.discipline_id,
            subject_id=session.subject_id,
            topic_id=session.topic_id,
            learning_objective_id=session.learning_objective_id,
            status=session.status,
            title=session.title,
            started_at=session.started_at,
            completed_at=session.completed_at,
            abandoned_at=session.abandoned_at,
            created_at=session.created_at,
            updated_at=session.updated_at,
            items=[
                PracticeSessionItemView(
                    id=si.id,
                    order_index=si.order_index,
                    item=self._to_item_view(si.practice_item),
                )
                for si in ordered_items
            ],
            attempts=[self._to_attempt_view(a) for a in ordered_attempts],
        )
