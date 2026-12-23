import threading
import uuid
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.models.evaluation import (
    CriterionEvaluation,
    EvaluationRun,
    EvaluationRunStatus,
    TaskEvaluation,
)

if TYPE_CHECKING:
    pass


class EvaluatorError(Exception):
    """Base exception for evaluator execution errors."""


class EvaluatorNotFoundError(EvaluatorError):
    """Raised when an evaluator implementation is not registered."""


class EvaluatorRetryableError(EvaluatorError):
    """
    Raised when an evaluator encounters a transient failure that should be retried.
    Optional backoff_seconds overrides default exponential backoff calculation.
    """

    def __init__(self, message: str, backoff_seconds: int | None = None) -> None:
        super().__init__(message)
        self.backoff_seconds = backoff_seconds


class EvaluatorFatalError(EvaluatorError):
    """
    Raised when an evaluator encounters an unrecoverable failure.
    The run will be immediately transitioned to FAILED without retries.
    """


@dataclass(frozen=True)
class ClaimedRunContext:
    """
    Immutable context capturing claimed run metadata.
    Decoupled from any active database session to allow safe execution
    outside of database transactions without detached instance errors.
    """

    run_id: uuid.UUID
    attempt_id: uuid.UUID
    assessment_definition_id: uuid.UUID
    run_number: int
    evaluator_name: str
    evaluator_version: str
    schema_version: int
    rubric_snapshot_hash: str
    submission_snapshot_hash: str
    delivery_attempts: int
    max_delivery_attempts: int
    lease_token: uuid.UUID
    worker_id: str

    @classmethod
    def from_run(
        cls, run: EvaluationRun, lease_token: uuid.UUID
    ) -> "ClaimedRunContext":
        return cls(
            run_id=run.id,
            attempt_id=run.attempt_id,
            assessment_definition_id=run.assessment_definition_id,
            run_number=run.run_number,
            evaluator_name=run.evaluator_name,
            evaluator_version=run.evaluator_version,
            schema_version=run.schema_version,
            rubric_snapshot_hash=run.rubric_snapshot_hash,
            submission_snapshot_hash=run.submission_snapshot_hash,
            delivery_attempts=run.delivery_attempts,
            max_delivery_attempts=run.max_delivery_attempts,
            lease_token=lease_token,
            worker_id=run.worker_id or "unknown_worker",
        )


@dataclass
class EvaluationResult:
    """
    Evaluation execution outcome produced by an evaluator implementation.
    Contains task and criterion evaluation records to be persisted atomically
    under the lease fence.
    """

    task_evaluations: Sequence[
        TaskEvaluation | tuple[TaskEvaluation, Sequence[CriterionEvaluation]]
    ]
    final_status: EvaluationRunStatus = EvaluationRunStatus.COMPLETED


class BaseEvaluator(ABC):
    """
    Abstract base class for all assessment evaluators.
    Evaluator implementations must execute outside database transactions.
    """

    @property
    @abstractmethod
    def name(self) -> str:
        """Unique evaluator identifier matching EvaluationRun.evaluator_name."""
        ...

    @property
    @abstractmethod
    def version(self) -> str:
        """Evaluator implementation version string."""
        ...

    @abstractmethod
    def evaluate(self, context: ClaimedRunContext) -> EvaluationResult:
        """
        Executes evaluation logic outside database transactions.
        Must return EvaluationResult or raise EvaluatorRetryableError / EvaluatorFatalError.
        """
        ...


class EvaluatorRegistry:
    """
    Thread-safe registry for evaluator implementations.
    Guarantees explicit resolution; missing evaluators must fail explicitly.
    """

    def __init__(self) -> None:
        self._evaluators: dict[str, BaseEvaluator] = {}
        self._lock = threading.Lock()

    def register(self, evaluator: BaseEvaluator) -> None:
        """Registers an evaluator instance keyed by its name."""
        with self._lock:
            self._evaluators[evaluator.name] = evaluator

    def unregister(self, name: str) -> None:
        """Unregisters an evaluator by name."""
        with self._lock:
            self._evaluators.pop(name, None)

    def get(self, name: str) -> BaseEvaluator | None:
        """Returns the registered evaluator or None if not found."""
        with self._lock:
            return self._evaluators.get(name)

    def clear(self) -> None:
        """Clears all registered evaluators."""
        with self._lock:
            self._evaluators.clear()

    def list_evaluators(self) -> list[str]:
        """Lists all registered evaluator names."""
        with self._lock:
            return sorted(self._evaluators.keys())


default_evaluator_registry = EvaluatorRegistry()


def _init_default_registry() -> None:
    from app.workers.evaluators.standard import StandardAssessmentEvaluator

    default_evaluator_registry.register(StandardAssessmentEvaluator())


_init_default_registry()
