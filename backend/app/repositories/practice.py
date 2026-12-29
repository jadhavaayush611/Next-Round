import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.models.learning_content import ContentStatus, LearningDifficulty
from app.models.practice import (
    PracticeAttempt,
    PracticeEvaluation,
    PracticeItem,
    PracticeQuestionType,
    PracticeSession,
    PracticeSessionItem,
    PracticeSessionStatus,
)
from app.models.taxonomy import (
    DisciplineSubject,
    LearningObjective,
    Subject,
    Topic,
    TopicSkill,
)
from app.repositories.base import BaseRepository


class PracticeItemRepository(BaseRepository[PracticeItem]):
    """Repository for querying versioned PracticeItem records."""

    def __init__(self, db: Session):
        super().__init__(PracticeItem, db)

    def _active_taxonomy_filter(self, stmt: Any) -> Any:
        return (
            stmt.join(Topic, Topic.id == self.model.topic_id)
            .join(Subject, Subject.id == Topic.subject_id)
            .outerjoin(
                LearningObjective,
                LearningObjective.id == self.model.learning_objective_id,
            )
            .where(
                Topic.is_active.is_(True),
                Subject.is_active.is_(True),
                or_(
                    self.model.learning_objective_id.is_(None),
                    LearningObjective.is_active.is_(True),
                ),
            )
        )

    def _apply_for_update(self, stmt: Any) -> Any:
        stmt = stmt.execution_options(populate_existing=True)
        bind = self.db.get_bind()
        if bind is not None and bind.dialect.name == "postgresql":
            return stmt.with_for_update()
        return stmt

    def get_by_id(
        self, item_id: uuid.UUID, *, for_update: bool = False
    ) -> PracticeItem | None:
        stmt = (
            select(self.model)
            .options(
                selectinload(self.model.topic).selectinload(Topic.subject),
                selectinload(self.model.learning_objective),
            )
            .where(self.model.id == item_id)
        )
        if for_update:
            stmt = self._apply_for_update(stmt)
        return self.db.execute(stmt).scalar_one_or_none()

    def get_max_version(self, identifier: str) -> int:
        cleaned = identifier.strip().lower()
        stmt = select(func.max(self.model.version)).where(
            func.lower(self.model.identifier) == cleaned
        )
        res = self.db.execute(stmt).scalar_one_or_none()
        return res if res is not None else 0

    def add_item(self, item: PracticeItem) -> PracticeItem:
        self.db.add(item)
        self.db.flush()
        return item

    def list_authored(
        self,
        *,
        identifier: str | None = None,
        status: ContentStatus | None = None,
        topic_id: uuid.UUID | None = None,
        question_type: PracticeQuestionType | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[PracticeItem], int]:
        base_stmt = select(self.model).options(
            selectinload(self.model.topic).selectinload(Topic.subject),
            selectinload(self.model.learning_objective),
        )
        count_stmt = select(func.count(self.model.id))

        if identifier is not None:
            cleaned = identifier.strip().lower()
            base_stmt = base_stmt.where(func.lower(self.model.identifier) == cleaned)
            count_stmt = count_stmt.where(func.lower(self.model.identifier) == cleaned)
        if status is not None:
            base_stmt = base_stmt.where(self.model.status == status)
            count_stmt = count_stmt.where(self.model.status == status)
        if topic_id is not None:
            base_stmt = base_stmt.where(self.model.topic_id == topic_id)
            count_stmt = count_stmt.where(self.model.topic_id == topic_id)
        if question_type is not None:
            base_stmt = base_stmt.where(self.model.question_type == question_type)
            count_stmt = count_stmt.where(self.model.question_type == question_type)

        total = self.db.execute(count_stmt).scalar_one() or 0
        rows = (
            self.db.execute(
                base_stmt.order_by(
                    self.model.identifier.asc(),
                    self.model.version.desc(),
                    self.model.id.asc(),
                )
                .limit(limit)
                .offset(offset)
            )
            .scalars()
            .all()
        )
        return list(rows), int(total)

    def get_published_by_id(self, item_id: uuid.UUID) -> PracticeItem | None:
        stmt = self._active_taxonomy_filter(
            select(self.model)
            .options(
                selectinload(self.model.topic).selectinload(Topic.subject),
                selectinload(self.model.learning_objective),
            )
            .where(
                self.model.id == item_id,
                self.model.status == ContentStatus.PUBLISHED,
            )
        )
        return self.db.execute(stmt).scalar_one_or_none()

    def get_published_by_ids_ordered(
        self, item_ids: Sequence[uuid.UUID]
    ) -> list[PracticeItem]:
        """
        Fetch latest eligible PUBLISHED items matching item_ids (active taxonomy only)
        and return them in the exact order of item_ids. Superseded PUBLISHED versions
        cannot enter new sessions, while existing sessions retain their pinned UUIDs.
        """
        if not item_ids:
            return []
        latest_pub_subq = (
            select(
                self.model.identifier.label("sub_identifier"),
                func.max(self.model.version).label("max_version"),
            )
            .where(self.model.status == ContentStatus.PUBLISHED)
            .group_by(self.model.identifier)
            .subquery()
        )
        stmt = self._active_taxonomy_filter(
            select(self.model)
            .options(
                selectinload(self.model.topic).selectinload(Topic.subject),
                selectinload(self.model.learning_objective),
            )
            .join(
                latest_pub_subq,
                and_(
                    self.model.identifier == latest_pub_subq.c.sub_identifier,
                    self.model.version == latest_pub_subq.c.max_version,
                ),
            )
            .where(
                self.model.id.in_(list(item_ids)),
                self.model.status == ContentStatus.PUBLISHED,
            )
        )
        rows = self.db.execute(stmt).scalars().all()
        by_id = {row.id: row for row in rows}
        return [by_id[item_id] for item_id in item_ids if item_id in by_id]

    def _build_eligible_published_stmt(
        self,
        *,
        discipline_id: uuid.UUID | None = None,
        subject_id: uuid.UUID | None = None,
        topic_id: uuid.UUID | None = None,
        learning_objective_id: uuid.UUID | None = None,
        skill_id: uuid.UUID | None = None,
        question_type: PracticeQuestionType | None = None,
        difficulty: LearningDifficulty | None = None,
    ) -> Any:
        latest_pub_subq = (
            select(
                self.model.identifier.label("sub_identifier"),
                func.max(self.model.version).label("max_version"),
            )
            .where(self.model.status == ContentStatus.PUBLISHED)
            .group_by(self.model.identifier)
            .subquery()
        )

        stmt = self._active_taxonomy_filter(
            select(self.model)
            .options(
                selectinload(self.model.topic).selectinload(Topic.subject),
                selectinload(self.model.learning_objective),
            )
            .join(
                latest_pub_subq,
                and_(
                    self.model.identifier == latest_pub_subq.c.sub_identifier,
                    self.model.version == latest_pub_subq.c.max_version,
                ),
            )
            .where(self.model.status == ContentStatus.PUBLISHED)
        )

        if discipline_id is not None:
            disc_subq = select(DisciplineSubject.subject_id).where(
                DisciplineSubject.discipline_id == discipline_id
            )
            stmt = stmt.where(Topic.subject_id.in_(disc_subq))
        if subject_id is not None:
            stmt = stmt.where(Topic.subject_id == subject_id)
        if topic_id is not None:
            stmt = stmt.where(self.model.topic_id == topic_id)
        if learning_objective_id is not None:
            stmt = stmt.where(self.model.learning_objective_id == learning_objective_id)
        if skill_id is not None:
            skill_subq = select(TopicSkill.topic_id).where(
                TopicSkill.skill_id == skill_id
            )
            stmt = stmt.where(self.model.topic_id.in_(skill_subq))
        if question_type is not None:
            stmt = stmt.where(self.model.question_type == question_type)
        if difficulty is not None:
            stmt = stmt.where(self.model.difficulty == difficulty)
        return stmt

    def list_eligible_published(
        self,
        *,
        discipline_id: uuid.UUID | None = None,
        subject_id: uuid.UUID | None = None,
        topic_id: uuid.UUID | None = None,
        learning_objective_id: uuid.UUID | None = None,
        skill_id: uuid.UUID | None = None,
        question_type: PracticeQuestionType | None = None,
        difficulty: LearningDifficulty | None = None,
        limit: int = 10,
    ) -> list[PracticeItem]:
        """
        List latest PUBLISHED PracticeItem version per identifier matching
        the requested filters and active taxonomy, in deterministic order.
        """
        stmt = (
            self._build_eligible_published_stmt(
                discipline_id=discipline_id,
                subject_id=subject_id,
                topic_id=topic_id,
                learning_objective_id=learning_objective_id,
                skill_id=skill_id,
                question_type=question_type,
                difficulty=difficulty,
            )
            .order_by(
                self.model.identifier.asc(),
                self.model.version.desc(),
                self.model.id.asc(),
            )
            .limit(limit)
        )

        return list(self.db.execute(stmt).scalars().all())

    def list_eligible_published_paginated(
        self,
        *,
        discipline_id: uuid.UUID | None = None,
        subject_id: uuid.UUID | None = None,
        topic_id: uuid.UUID | None = None,
        learning_objective_id: uuid.UUID | None = None,
        skill_id: uuid.UUID | None = None,
        question_type: PracticeQuestionType | None = None,
        difficulty: LearningDifficulty | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[PracticeItem], int]:
        base_stmt = self._build_eligible_published_stmt(
            discipline_id=discipline_id,
            subject_id=subject_id,
            topic_id=topic_id,
            learning_objective_id=learning_objective_id,
            skill_id=skill_id,
            question_type=question_type,
            difficulty=difficulty,
        )
        count_stmt = select(func.count()).select_from(base_stmt.subquery())
        total = self.db.execute(count_stmt).scalar_one() or 0
        items = (
            self.db.execute(
                base_stmt.order_by(
                    self.model.identifier.asc(),
                    self.model.version.desc(),
                    self.model.id.asc(),
                )
                .limit(limit)
                .offset(offset)
            )
            .scalars()
            .all()
        )
        return list(items), int(total)


class PracticeSessionRepository(BaseRepository[PracticeSession]):
    """
    Repository for candidate-owned PracticeSession entities.
    Flushes without committing; transaction boundaries are owned by PracticeService.
    """

    def __init__(self, db: Session):
        super().__init__(PracticeSession, db)

    def _apply_for_update(self, stmt: Any) -> Any:
        stmt = stmt.execution_options(populate_existing=True)
        bind = self.db.get_bind()
        if bind is not None and bind.dialect.name == "postgresql":
            return stmt.with_for_update()
        return stmt

    def add_session(self, session: PracticeSession) -> PracticeSession:
        self.db.add(session)
        self.db.flush()
        return session

    def get_candidate_session(
        self,
        session_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        for_update: bool = False,
        include_details: bool = True,
    ) -> PracticeSession | None:
        stmt = select(self.model).where(
            self.model.id == session_id,
            self.model.user_id == user_id,
        )
        if include_details:
            stmt = stmt.options(
                selectinload(self.model.session_items).selectinload(
                    PracticeSessionItem.practice_item
                ),
                selectinload(self.model.attempts).selectinload(
                    PracticeAttempt.evaluation
                ),
            )
        if for_update:
            stmt = self._apply_for_update(stmt)
        return self.db.execute(stmt).scalar_one_or_none()

    def list_candidate_sessions(
        self,
        user_id: uuid.UUID,
        *,
        status: PracticeSessionStatus | None = None,
        topic_id: uuid.UUID | None = None,
        limit: int = 20,
        offset: int = 0,
        include_details: bool = False,
    ) -> tuple[Sequence[PracticeSession], int]:
        base_stmt = select(self.model).where(self.model.user_id == user_id)
        if include_details:
            base_stmt = base_stmt.options(
                selectinload(self.model.session_items).selectinload(
                    PracticeSessionItem.practice_item
                ),
                selectinload(self.model.attempts).selectinload(
                    PracticeAttempt.evaluation
                ),
            )
        count_stmt = select(func.count(self.model.id)).where(
            self.model.user_id == user_id
        )

        if status is not None:
            base_stmt = base_stmt.where(self.model.status == status)
            count_stmt = count_stmt.where(self.model.status == status)
        if topic_id is not None:
            base_stmt = base_stmt.where(self.model.topic_id == topic_id)
            count_stmt = count_stmt.where(self.model.topic_id == topic_id)

        total = self.db.execute(count_stmt).scalar_one() or 0
        items = (
            self.db.execute(
                base_stmt.order_by(self.model.created_at.desc(), self.model.id.desc())
                .limit(limit)
                .offset(offset)
            )
            .scalars()
            .all()
        )
        return items, int(total)

    def update_lifecycle(
        self,
        session: PracticeSession,
        *,
        status: PracticeSessionStatus,
        updated_at: datetime,
        completed_at: datetime | None = None,
        abandoned_at: datetime | None = None,
    ) -> PracticeSession:
        session.status = status
        session.updated_at = updated_at
        if completed_at is not None:
            session.completed_at = completed_at
        if abandoned_at is not None:
            session.abandoned_at = abandoned_at
        self.db.add(session)
        self.db.flush()
        return session


class PracticeSessionItemRepository(BaseRepository[PracticeSessionItem]):
    """Repository for pinned PracticeSessionItem records."""

    def __init__(self, db: Session):
        super().__init__(PracticeSessionItem, db)

    def add_all(
        self, items: Sequence[PracticeSessionItem]
    ) -> list[PracticeSessionItem]:
        self.db.add_all(items)
        self.db.flush()
        return list(items)

    def list_by_session(self, session_id: uuid.UUID) -> Sequence[PracticeSessionItem]:
        stmt = (
            select(self.model)
            .options(selectinload(self.model.practice_item))
            .where(self.model.session_id == session_id)
            .order_by(self.model.order_index.asc())
        )
        return self.db.execute(stmt).scalars().all()

    def get_pinned_item(
        self, session_id: uuid.UUID, practice_item_id: uuid.UUID
    ) -> PracticeSessionItem | None:
        stmt = (
            select(self.model)
            .options(selectinload(self.model.practice_item))
            .where(
                self.model.session_id == session_id,
                self.model.practice_item_id == practice_item_id,
            )
        )
        return self.db.execute(stmt).scalar_one_or_none()


class PracticeAttemptRepository(BaseRepository[PracticeAttempt]):
    """Repository for PracticeAttempt records."""

    def __init__(self, db: Session):
        super().__init__(PracticeAttempt, db)

    def add_attempt(self, attempt: PracticeAttempt) -> PracticeAttempt:
        self.db.add(attempt)
        self.db.flush()
        return attempt

    def list_by_session_item(
        self, session_id: uuid.UUID, practice_item_id: uuid.UUID
    ) -> Sequence[PracticeAttempt]:
        stmt = (
            select(self.model)
            .options(selectinload(self.model.evaluation))
            .where(
                self.model.session_id == session_id,
                self.model.practice_item_id == practice_item_id,
            )
            .order_by(self.model.attempt_number.asc())
        )
        return self.db.execute(stmt).scalars().all()

    def get_next_attempt_number(
        self, session_id: uuid.UUID, practice_item_id: uuid.UUID
    ) -> int:
        """
        Compute next sequential attempt_number for (session_id, practice_item_id).
        Must be called while holding a lock on the parent PracticeSession row.
        """
        stmt = select(func.max(self.model.attempt_number)).where(
            self.model.session_id == session_id,
            self.model.practice_item_id == practice_item_id,
        )
        current_max = self.db.execute(stmt).scalar_one_or_none()
        return (current_max or 0) + 1

    def get_by_idempotency_key(
        self,
        session_id: uuid.UUID,
        practice_item_id: uuid.UUID,
        idempotency_key: str,
    ) -> PracticeAttempt | None:
        stmt = (
            select(self.model)
            .options(selectinload(self.model.evaluation))
            .where(
                self.model.session_id == session_id,
                self.model.practice_item_id == practice_item_id,
                self.model.idempotency_key == idempotency_key,
            )
        )
        return self.db.execute(stmt).scalar_one_or_none()


class PracticeEvaluationRepository(BaseRepository[PracticeEvaluation]):
    """Repository for one-to-one PracticeEvaluation records."""

    def __init__(self, db: Session):
        super().__init__(PracticeEvaluation, db)

    def add_evaluation(self, evaluation: PracticeEvaluation) -> PracticeEvaluation:
        self.db.add(evaluation)
        self.db.flush()
        return evaluation

    def get_by_attempt_id(self, attempt_id: uuid.UUID) -> PracticeEvaluation | None:
        stmt = select(self.model).where(self.model.attempt_id == attempt_id)
        return self.db.execute(stmt).scalar_one_or_none()
