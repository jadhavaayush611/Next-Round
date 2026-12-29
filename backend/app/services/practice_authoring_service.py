import hashlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.learning_content import ContentStatus, LearningDifficulty
from app.models.practice import PracticeItem, PracticeQuestionType
from app.models.taxonomy import LearningObjective, Subject, Topic
from app.models.user import User
from app.repositories.practice import PracticeItemRepository
from app.schemas.learning_content import validate_identifier_slug, validate_safe_text
from app.schemas.task_submission import calculate_payload_bytes, canonical_json_dumps
from app.services.evaluators.contracts import EvaluatorConfigError
from app.services.evaluators.mcq import (
    validate_mcq_candidate_payload,
    validate_mcq_evaluator_config,
)
from app.services.evaluators.numerical import (
    validate_numerical_candidate_payload,
    validate_numerical_evaluator_config,
)
from app.services.evaluators.self_assessed import (
    validate_self_assessed_candidate_payload,
    validate_self_assessed_evaluator_config,
)

MAX_PROMPT_BYTES = 64 * 1024  # 64 KB
MAX_HINT_BYTES = 16 * 1024  # 16 KB
MAX_EXPLANATION_BYTES = 64 * 1024  # 64 KB
MAX_CANDIDATE_PAYLOAD_BYTES = 64 * 1024  # 64 KB
MAX_EVALUATOR_CONFIG_BYTES = 64 * 1024  # 64 KB
MAX_ESTIMATED_MINUTES = 480

_FORBIDDEN_CANDIDATE_KEYS: frozenset[str] = frozenset(
    {
        "correct_option_ids",
        "expected_value",
        "tolerance_abs",
        "tolerance_rel",
        "reference_solution_markdown",
        "evaluator_config",
        "explanation_markdown",
    }
)
_MCQ_EVALUATOR_KEYS: frozenset[str] = frozenset(
    {"correct_option_ids", "reveal_explanation_on_submit"}
)
_NUMERICAL_EVALUATOR_KEYS: frozenset[str] = frozenset(
    {
        "expected_value",
        "tolerance_abs",
        "tolerance_rel",
        "unit",
        "reveal_explanation_on_submit",
    }
)
_SELF_ASSESSED_EVALUATOR_KEYS: frozenset[str] = frozenset(
    {"reference_solution_markdown", "reveal_reference_after_submit"}
)


class PracticeAuthoringError(Exception):
    """Base exception for admin practice authoring operations."""


class PracticeAuthoringNotFoundError(PracticeAuthoringError):
    """Raised when a practice item or taxonomy target does not exist."""


class PracticeAuthoringConflictError(PracticeAuthoringError):
    """Raised on immutability, lifecycle state, or version uniqueness conflicts."""


class PracticeAuthoringValidationError(PracticeAuthoringError):
    """Raised when authoring payload, taxonomy, or evaluator contract validation fails."""


@dataclass(frozen=True)
class PracticeItemAuthorView:
    """Full admin-only representation of a PracticeItem including evaluator_config."""

    id: uuid.UUID
    identifier: str
    version: int
    status: ContentStatus
    topic_id: uuid.UUID
    learning_objective_id: uuid.UUID | None
    question_type: PracticeQuestionType
    title: str
    prompt_markdown: str
    hint_markdown: str | None
    difficulty: LearningDifficulty
    estimated_minutes: int | None
    candidate_payload: dict[str, Any]
    evaluator_config: dict[str, Any]
    explanation_markdown: str | None
    content_hash: str
    created_by: uuid.UUID | None
    published_at: datetime | None
    archived_at: datetime | None
    created_at: datetime
    updated_at: datetime


def compute_practice_item_hash(
    *,
    identifier: str,
    topic_id: uuid.UUID,
    learning_objective_id: uuid.UUID | None,
    question_type: PracticeQuestionType,
    title: str,
    prompt_markdown: str,
    hint_markdown: str | None,
    difficulty: LearningDifficulty,
    estimated_minutes: int | None,
    candidate_payload: dict[str, Any],
    evaluator_config: dict[str, Any],
    explanation_markdown: str | None,
) -> str:
    """Compute deterministic SHA-256 hash over canonicalized PracticeItem fields."""
    payload = {
        "identifier": identifier.strip().lower(),
        "topic_id": str(topic_id),
        "learning_objective_id": (
            str(learning_objective_id) if learning_objective_id is not None else None
        ),
        "question_type": question_type.value,
        "title": title,
        "prompt_markdown": prompt_markdown,
        "hint_markdown": hint_markdown,
        "difficulty": difficulty.value,
        "estimated_minutes": estimated_minutes,
        "candidate_payload": candidate_payload,
        "evaluator_config": evaluator_config,
        "explanation_markdown": explanation_markdown,
    }
    canonical = canonical_json_dumps(payload)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class PracticeAuthoringService:
    """
    Admin-only domain service for creating, editing, revising, publishing,
    and archiving versioned PracticeItem records.
    """

    def __init__(self, db: Session):
        self.db = db
        self.item_repo = PracticeItemRepository(db)

    def _is_postgres(self) -> bool:
        bind = self.db.get_bind()
        return bind is not None and bind.dialect.name == "postgresql"

    def _acquire_identifier_lock(self, identifier: str) -> None:
        if self._is_postgres():
            self.db.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
                {"lock_key": f"practice_item:{identifier}"},
            )

    # ==========================================================================
    # Read Operations
    # ==========================================================================

    def list_items(
        self,
        *,
        identifier: str | None = None,
        status: ContentStatus | None = None,
        topic_id: uuid.UUID | None = None,
        question_type: PracticeQuestionType | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[PracticeItemAuthorView], int]:
        cleaned_ident: str | None = None
        if identifier is not None:
            try:
                cleaned_ident = validate_identifier_slug(identifier)
            except ValueError as exc:
                raise PracticeAuthoringValidationError(str(exc)) from exc

        items, total = self.item_repo.list_authored(
            identifier=cleaned_ident,
            status=status,
            topic_id=topic_id,
            question_type=question_type,
            limit=limit,
            offset=offset,
        )
        return [self._to_author_view(item) for item in items], total

    def get_item(self, item_id: uuid.UUID) -> PracticeItemAuthorView:
        item = self.item_repo.get_by_id(item_id)
        if item is None:
            raise PracticeAuthoringNotFoundError(
                f"Practice item '{item_id}' was not found."
            )
        return self._to_author_view(item)

    # ==========================================================================
    # Write & Lifecycle Operations
    # ==========================================================================

    def create_draft_item(
        self,
        *,
        identifier: str,
        topic_id: uuid.UUID,
        learning_objective_id: uuid.UUID | None,
        question_type: PracticeQuestionType,
        title: str,
        prompt_markdown: str,
        hint_markdown: str | None,
        difficulty: LearningDifficulty,
        estimated_minutes: int | None,
        candidate_payload: dict[str, Any],
        evaluator_config: dict[str, Any],
        explanation_markdown: str | None,
        author: User,
    ) -> PracticeItemAuthorView:
        try:
            cleaned_ident = validate_identifier_slug(identifier)
        except ValueError as exc:
            raise PracticeAuthoringValidationError(str(exc)) from exc

        (
            cleaned_title,
            cleaned_prompt,
            cleaned_hint,
            cleaned_explanation,
        ) = self._validate_content_fields(
            title=title,
            prompt_markdown=prompt_markdown,
            hint_markdown=hint_markdown,
            explanation_markdown=explanation_markdown,
            estimated_minutes=estimated_minutes,
        )
        self._validate_taxonomy(topic_id, learning_objective_id)
        self._validate_question_contract(
            identifier=cleaned_ident,
            question_type=question_type,
            candidate_payload=candidate_payload,
            evaluator_config=evaluator_config,
        )

        content_hash = compute_practice_item_hash(
            identifier=cleaned_ident,
            topic_id=topic_id,
            learning_objective_id=learning_objective_id,
            question_type=question_type,
            title=cleaned_title,
            prompt_markdown=cleaned_prompt,
            hint_markdown=cleaned_hint,
            difficulty=difficulty,
            estimated_minutes=estimated_minutes,
            candidate_payload=candidate_payload,
            evaluator_config=evaluator_config,
            explanation_markdown=cleaned_explanation,
        )

        now = datetime.now(UTC)
        try:
            self._acquire_identifier_lock(cleaned_ident)
            if self.item_repo.get_max_version(cleaned_ident) > 0:
                raise PracticeAuthoringConflictError(
                    f"Practice item identifier '{cleaned_ident}' already exists. "
                    "Use revise to create a new draft version."
                )

            item = PracticeItem(
                identifier=cleaned_ident,
                version=1,
                status=ContentStatus.DRAFT,
                topic_id=topic_id,
                learning_objective_id=learning_objective_id,
                question_type=question_type,
                title=cleaned_title,
                prompt_markdown=cleaned_prompt,
                hint_markdown=cleaned_hint,
                difficulty=difficulty,
                estimated_minutes=estimated_minutes,
                candidate_payload=candidate_payload,
                evaluator_config=evaluator_config,
                explanation_markdown=cleaned_explanation,
                content_hash=content_hash,
                created_by=author.id,
                created_at=now,
                updated_at=now,
            )
            self.item_repo.add_item(item)
            self.db.commit()
            self.db.refresh(item)
            return self._to_author_view(item)
        except IntegrityError as exc:
            self.db.rollback()
            raise PracticeAuthoringConflictError(
                f"Practice item identifier '{cleaned_ident}' already exists."
            ) from exc
        except Exception:
            self.db.rollback()
            raise

    def update_draft_item(
        self,
        item_id: uuid.UUID,
        *,
        topic_id: uuid.UUID | None = None,
        learning_objective_id: uuid.UUID | None = None,
        clear_learning_objective: bool = False,
        question_type: PracticeQuestionType | None = None,
        title: str | None = None,
        prompt_markdown: str | None = None,
        hint_markdown: str | None = None,
        clear_hint: bool = False,
        difficulty: LearningDifficulty | None = None,
        estimated_minutes: int | None = None,
        clear_estimated_minutes: bool = False,
        candidate_payload: dict[str, Any] | None = None,
        evaluator_config: dict[str, Any] | None = None,
        explanation_markdown: str | None = None,
        clear_explanation: bool = False,
    ) -> PracticeItemAuthorView:
        try:
            item = self.item_repo.get_by_id(item_id, for_update=True)
            if item is None:
                raise PracticeAuthoringNotFoundError(
                    f"Practice item '{item_id}' was not found."
                )
            if item.status != ContentStatus.DRAFT:
                raise PracticeAuthoringConflictError(
                    f"Cannot modify practice item with status '{item.status.value}'. "
                    "Only DRAFT items may be edited."
                )

            new_topic_id = topic_id if topic_id is not None else item.topic_id
            if clear_learning_objective:
                new_lo_id = None
            elif learning_objective_id is not None:
                new_lo_id = learning_objective_id
            else:
                new_lo_id = item.learning_objective_id

            new_type = (
                question_type if question_type is not None else item.question_type
            )
            new_title = title if title is not None else item.title
            new_prompt = (
                prompt_markdown if prompt_markdown is not None else item.prompt_markdown
            )
            if clear_hint:
                new_hint = None
            elif hint_markdown is not None:
                new_hint = hint_markdown
            else:
                new_hint = item.hint_markdown

            new_diff = difficulty if difficulty is not None else item.difficulty
            if clear_estimated_minutes:
                new_est = None
            elif estimated_minutes is not None:
                new_est = estimated_minutes
            else:
                new_est = item.estimated_minutes

            new_cand_payload = (
                candidate_payload
                if candidate_payload is not None
                else item.candidate_payload
            )
            new_eval_cfg = (
                evaluator_config
                if evaluator_config is not None
                else item.evaluator_config
            )
            if clear_explanation:
                new_expl = None
            elif explanation_markdown is not None:
                new_expl = explanation_markdown
            else:
                new_expl = item.explanation_markdown

            (
                cleaned_title,
                cleaned_prompt,
                cleaned_hint,
                cleaned_expl,
            ) = self._validate_content_fields(
                title=new_title,
                prompt_markdown=new_prompt,
                hint_markdown=new_hint,
                explanation_markdown=new_expl,
                estimated_minutes=new_est,
            )
            self._validate_taxonomy(new_topic_id, new_lo_id)
            self._validate_question_contract(
                identifier=item.identifier,
                question_type=new_type,
                candidate_payload=new_cand_payload,
                evaluator_config=new_eval_cfg,
            )

            item.topic_id = new_topic_id
            item.learning_objective_id = new_lo_id
            item.question_type = new_type
            item.title = cleaned_title
            item.prompt_markdown = cleaned_prompt
            item.hint_markdown = cleaned_hint
            item.difficulty = new_diff
            item.estimated_minutes = new_est
            item.candidate_payload = new_cand_payload
            item.evaluator_config = new_eval_cfg
            item.explanation_markdown = cleaned_expl
            item.content_hash = compute_practice_item_hash(
                identifier=item.identifier,
                topic_id=new_topic_id,
                learning_objective_id=new_lo_id,
                question_type=new_type,
                title=cleaned_title,
                prompt_markdown=cleaned_prompt,
                hint_markdown=cleaned_hint,
                difficulty=new_diff,
                estimated_minutes=new_est,
                candidate_payload=new_cand_payload,
                evaluator_config=new_eval_cfg,
                explanation_markdown=cleaned_expl,
            )
            item.updated_at = datetime.now(UTC)
            self.db.add(item)
            self.db.commit()
            self.db.refresh(item)
            return self._to_author_view(item)
        except Exception:
            self.db.rollback()
            raise

    def revise_item(
        self,
        item_id: uuid.UUID,
        *,
        author: User,
    ) -> PracticeItemAuthorView:
        """
        Create the next DRAFT version from an existing PUBLISHED PracticeItem.
        Serializes version allocation per identifier via PostgreSQL advisory lock.
        """
        try:
            source = self.item_repo.get_by_id(item_id)
            if source is None:
                raise PracticeAuthoringNotFoundError(
                    f"Practice item '{item_id}' was not found."
                )
            if source.status != ContentStatus.PUBLISHED:
                raise PracticeAuthoringConflictError(
                    f"Cannot revise practice item with status '{source.status.value}'. "
                    "Only PUBLISHED items may be revised."
                )

            self._acquire_identifier_lock(source.identifier)
            next_version = self.item_repo.get_max_version(source.identifier) + 1
            now = datetime.now(UTC)

            cand_copy = dict(source.candidate_payload)
            eval_copy = dict(source.evaluator_config)
            content_hash = compute_practice_item_hash(
                identifier=source.identifier,
                topic_id=source.topic_id,
                learning_objective_id=source.learning_objective_id,
                question_type=source.question_type,
                title=source.title,
                prompt_markdown=source.prompt_markdown,
                hint_markdown=source.hint_markdown,
                difficulty=source.difficulty,
                estimated_minutes=source.estimated_minutes,
                candidate_payload=cand_copy,
                evaluator_config=eval_copy,
                explanation_markdown=source.explanation_markdown,
            )

            draft = PracticeItem(
                identifier=source.identifier,
                version=next_version,
                status=ContentStatus.DRAFT,
                topic_id=source.topic_id,
                learning_objective_id=source.learning_objective_id,
                question_type=source.question_type,
                title=source.title,
                prompt_markdown=source.prompt_markdown,
                hint_markdown=source.hint_markdown,
                difficulty=source.difficulty,
                estimated_minutes=source.estimated_minutes,
                candidate_payload=cand_copy,
                evaluator_config=eval_copy,
                explanation_markdown=source.explanation_markdown,
                content_hash=content_hash,
                created_by=author.id,
                published_at=None,
                archived_at=None,
                created_at=now,
                updated_at=now,
            )
            self.item_repo.add_item(draft)
            self.db.commit()
            self.db.refresh(draft)
            return self._to_author_view(draft)
        except IntegrityError as exc:
            self.db.rollback()
            raise PracticeAuthoringConflictError(
                "Concurrent revision conflict while allocating next item version."
            ) from exc
        except Exception:
            self.db.rollback()
            raise

    def publish_item(self, item_id: uuid.UUID) -> PracticeItemAuthorView:
        """
        Validate complete candidate payload, evaluator contract, taxonomy, and
        content_hash, then transition DRAFT -> PUBLISHED.
        """
        try:
            item = self.item_repo.get_by_id(item_id, for_update=True)
            if item is None:
                raise PracticeAuthoringNotFoundError(
                    f"Practice item '{item_id}' was not found."
                )
            if item.status != ContentStatus.DRAFT:
                raise PracticeAuthoringConflictError(
                    f"Cannot publish practice item with status '{item.status.value}'. "
                    "Only DRAFT items may be published."
                )

            (
                cleaned_title,
                cleaned_prompt,
                cleaned_hint,
                cleaned_expl,
            ) = self._validate_content_fields(
                title=item.title,
                prompt_markdown=item.prompt_markdown,
                hint_markdown=item.hint_markdown,
                explanation_markdown=item.explanation_markdown,
                estimated_minutes=item.estimated_minutes,
            )
            self._validate_taxonomy(item.topic_id, item.learning_objective_id)
            self._validate_question_contract(
                identifier=item.identifier,
                question_type=item.question_type,
                candidate_payload=item.candidate_payload,
                evaluator_config=item.evaluator_config,
            )

            expected_hash = compute_practice_item_hash(
                identifier=item.identifier,
                topic_id=item.topic_id,
                learning_objective_id=item.learning_objective_id,
                question_type=item.question_type,
                title=cleaned_title,
                prompt_markdown=cleaned_prompt,
                hint_markdown=cleaned_hint,
                difficulty=item.difficulty,
                estimated_minutes=item.estimated_minutes,
                candidate_payload=item.candidate_payload,
                evaluator_config=item.evaluator_config,
                explanation_markdown=cleaned_expl,
            )
            if item.content_hash != expected_hash:
                raise PracticeAuthoringValidationError(
                    "Practice item content_hash verification failed prior to publication."
                )

            now = datetime.now(UTC)
            item.status = ContentStatus.PUBLISHED
            item.published_at = now
            item.updated_at = now
            self.db.add(item)
            self.db.commit()
            self.db.refresh(item)
            return self._to_author_view(item)
        except Exception:
            self.db.rollback()
            raise

    def archive_item(self, item_id: uuid.UUID) -> PracticeItemAuthorView:
        """
        Archive a PUBLISHED PracticeItem without modifying its content or disrupting
        existing pinned session references.
        """
        try:
            item = self.item_repo.get_by_id(item_id, for_update=True)
            if item is None:
                raise PracticeAuthoringNotFoundError(
                    f"Practice item '{item_id}' was not found."
                )
            if item.status != ContentStatus.PUBLISHED:
                raise PracticeAuthoringConflictError(
                    f"Cannot archive practice item with status '{item.status.value}'. "
                    "Only PUBLISHED items may be archived."
                )

            now = datetime.now(UTC)
            item.status = ContentStatus.ARCHIVED
            item.archived_at = now
            item.updated_at = now
            self.db.add(item)
            self.db.commit()
            self.db.refresh(item)
            return self._to_author_view(item)
        except Exception:
            self.db.rollback()
            raise

    # ==========================================================================
    # Validation Helpers
    # ==========================================================================

    def _validate_content_fields(
        self,
        *,
        title: str,
        prompt_markdown: str,
        hint_markdown: str | None,
        explanation_markdown: str | None,
        estimated_minutes: int | None,
    ) -> tuple[str, str, str | None, str | None]:
        try:
            cleaned_title = validate_safe_text(
                title, field_name="title", allow_newlines=False, max_utf8_bytes=255
            )
            cleaned_prompt = validate_safe_text(
                prompt_markdown,
                field_name="prompt_markdown",
                allow_newlines=True,
                max_utf8_bytes=MAX_PROMPT_BYTES,
            )
            cleaned_hint: str | None = None
            if hint_markdown is not None and hint_markdown.strip():
                cleaned_hint = validate_safe_text(
                    hint_markdown,
                    field_name="hint_markdown",
                    allow_newlines=True,
                    max_utf8_bytes=MAX_HINT_BYTES,
                )
            cleaned_expl: str | None = None
            if explanation_markdown is not None and explanation_markdown.strip():
                cleaned_expl = validate_safe_text(
                    explanation_markdown,
                    field_name="explanation_markdown",
                    allow_newlines=True,
                    max_utf8_bytes=MAX_EXPLANATION_BYTES,
                )
        except ValueError as exc:
            raise PracticeAuthoringValidationError(str(exc)) from exc

        if estimated_minutes is not None:
            if (
                isinstance(estimated_minutes, bool)
                or estimated_minutes < 1
                or estimated_minutes > MAX_ESTIMATED_MINUTES
            ):
                raise PracticeAuthoringValidationError(
                    f"estimated_minutes must be between 1 and {MAX_ESTIMATED_MINUTES}."
                )

        return cleaned_title, cleaned_prompt, cleaned_hint, cleaned_expl

    def _validate_taxonomy(
        self, topic_id: uuid.UUID, learning_objective_id: uuid.UUID | None
    ) -> None:
        topic = self.db.get(Topic, topic_id)
        if topic is None or not topic.is_active:
            raise PracticeAuthoringValidationError(
                f"Active topic '{topic_id}' was not found."
            )
        subj = self.db.get(Subject, topic.subject_id)
        if subj is None or not subj.is_active:
            raise PracticeAuthoringValidationError(
                f"Topic '{topic_id}' belongs to an inactive subject."
            )
        if learning_objective_id is not None:
            lo = self.db.get(LearningObjective, learning_objective_id)
            if lo is None or not lo.is_active:
                raise PracticeAuthoringValidationError(
                    f"Active learning objective '{learning_objective_id}' was not found."
                )
            if lo.topic_id != topic_id:
                raise PracticeAuthoringValidationError(
                    f"Learning objective '{learning_objective_id}' does not belong to topic '{topic_id}'."
                )

    def _validate_question_contract(
        self,
        *,
        identifier: str,
        question_type: PracticeQuestionType,
        candidate_payload: Any,
        evaluator_config: Any,
    ) -> None:
        if not isinstance(candidate_payload, dict):
            raise PracticeAuthoringValidationError(
                "candidate_payload must be a JSON object."
            )
        if not isinstance(evaluator_config, dict):
            raise PracticeAuthoringValidationError(
                "evaluator_config must be a JSON object."
            )

        try:
            canonical_json_dumps(candidate_payload)
            canonical_json_dumps(evaluator_config)
        except (TypeError, ValueError) as exc:
            raise PracticeAuthoringValidationError(
                f"Payload is not strictly JSON compliant: {exc}"
            ) from exc

        cand_bytes = calculate_payload_bytes(candidate_payload)
        if cand_bytes > MAX_CANDIDATE_PAYLOAD_BYTES:
            raise PracticeAuthoringValidationError(
                f"candidate_payload size ({cand_bytes} bytes) exceeds maximum allowed "
                f"({MAX_CANDIDATE_PAYLOAD_BYTES} bytes)."
            )
        eval_bytes = calculate_payload_bytes(evaluator_config)
        if eval_bytes > MAX_EVALUATOR_CONFIG_BYTES:
            raise PracticeAuthoringValidationError(
                f"evaluator_config size ({eval_bytes} bytes) exceeds maximum allowed "
                f"({MAX_EVALUATOR_CONFIG_BYTES} bytes)."
            )

        forbidden_present = _FORBIDDEN_CANDIDATE_KEYS & set(candidate_payload.keys())
        if forbidden_present:
            raise PracticeAuthoringValidationError(
                f"candidate_payload must not contain private evaluator fields: {sorted(forbidden_present)}."
            )

        try:
            if question_type == PracticeQuestionType.MCQ:
                extra_eval = set(evaluator_config.keys()) - _MCQ_EVALUATOR_KEYS
                if extra_eval:
                    raise PracticeAuthoringValidationError(
                        f"MCQ evaluator_config contains unexpected keys: {sorted(extra_eval)}."
                    )
                valid_ids, multi_select = validate_mcq_candidate_payload(
                    candidate_payload, item_identifier=identifier
                )
                validate_mcq_evaluator_config(
                    evaluator_config,
                    valid_choice_ids=valid_ids,
                    multi_select=multi_select,
                    item_identifier=identifier,
                )
            elif question_type == PracticeQuestionType.NUMERICAL:
                extra_eval = set(evaluator_config.keys()) - _NUMERICAL_EVALUATOR_KEYS
                if extra_eval:
                    raise PracticeAuthoringValidationError(
                        f"NUMERICAL evaluator_config contains unexpected keys: {sorted(extra_eval)}."
                    )
                cand_cfg = validate_numerical_candidate_payload(
                    candidate_payload, item_identifier=identifier
                )
                validate_numerical_evaluator_config(
                    evaluator_config,
                    candidate_unit=cand_cfg.unit,
                    item_identifier=identifier,
                )
            elif question_type == PracticeQuestionType.SELF_ASSESSED:
                extra_eval = (
                    set(evaluator_config.keys()) - _SELF_ASSESSED_EVALUATOR_KEYS
                )
                if extra_eval:
                    raise PracticeAuthoringValidationError(
                        f"SELF_ASSESSED evaluator_config contains unexpected keys: {sorted(extra_eval)}."
                    )
                validate_self_assessed_candidate_payload(
                    candidate_payload, item_identifier=identifier
                )
                validate_self_assessed_evaluator_config(
                    evaluator_config, item_identifier=identifier
                )
            else:
                raise PracticeAuthoringValidationError(
                    f"Unsupported question type '{question_type}'."
                )
        except EvaluatorConfigError as exc:
            raise PracticeAuthoringValidationError(str(exc)) from exc

    @staticmethod
    def _to_author_view(item: PracticeItem) -> PracticeItemAuthorView:
        return PracticeItemAuthorView(
            id=item.id,
            identifier=item.identifier,
            version=item.version,
            status=item.status,
            topic_id=item.topic_id,
            learning_objective_id=item.learning_objective_id,
            question_type=item.question_type,
            title=item.title,
            prompt_markdown=item.prompt_markdown,
            hint_markdown=item.hint_markdown,
            difficulty=item.difficulty,
            estimated_minutes=item.estimated_minutes,
            candidate_payload=dict(item.candidate_payload),
            evaluator_config=dict(item.evaluator_config),
            explanation_markdown=item.explanation_markdown,
            content_hash=item.content_hash,
            created_by=item.created_by,
            published_at=item.published_at,
            archived_at=item.archived_at,
            created_at=item.created_at,
            updated_at=item.updated_at,
        )
