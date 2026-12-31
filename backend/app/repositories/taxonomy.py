import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.models.taxonomy import (
    DisciplineSubject,
    EngineeringDiscipline,
    LearningObjective,
    Subject,
    Topic,
    TopicPrerequisite,
    TopicSkill,
)
from app.repositories.base import BaseRepository


class EngineeringDisciplineRepository(BaseRepository[EngineeringDiscipline]):
    """Repository for querying EngineeringDiscipline entities."""

    def __init__(self, db: Session):
        super().__init__(EngineeringDiscipline, db)

    def get_by_id(self, discipline_id: uuid.UUID) -> EngineeringDiscipline | None:
        stmt = select(self.model).where(self.model.id == discipline_id)
        return self.db.execute(stmt).scalar_one_or_none()

    def get_by_identifier(self, identifier: str) -> EngineeringDiscipline | None:
        stripped = identifier.strip().lower()
        if not stripped:
            return None
        stmt = select(self.model).where(func.lower(self.model.identifier) == stripped)
        return self.db.execute(stmt).scalar_one_or_none()

    @staticmethod
    def _validate_pagination(limit: int, offset: int) -> None:
        if limit < 1 or limit > 100:
            raise ValueError("limit must be between 1 and 100.")
        if offset < 0:
            raise ValueError("offset must be non-negative.")

    def _list_stmt(self, *, include_inactive: bool = False) -> Any:
        stmt = select(self.model).order_by(self.model.name.asc(), self.model.id.asc())
        if not include_inactive:
            stmt = stmt.where(self.model.is_active.is_(True))
        return stmt

    def list_all(
        self, *, include_inactive: bool = False
    ) -> Sequence[EngineeringDiscipline]:
        return (
            self.db.execute(self._list_stmt(include_inactive=include_inactive))
            .scalars()
            .all()
        )

    def list_paginated(
        self,
        *,
        include_inactive: bool = False,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[Sequence[EngineeringDiscipline], int]:
        self._validate_pagination(limit, offset)
        base_stmt = self._list_stmt(include_inactive=include_inactive)
        total = (
            self.db.execute(
                select(func.count()).select_from(base_stmt.subquery())
            ).scalar_one()
            or 0
        )
        rows = self.db.execute(base_stmt.limit(limit).offset(offset)).scalars().all()
        return rows, int(total)

    def get_by_ids(
        self, discipline_ids: Sequence[uuid.UUID]
    ) -> Sequence[EngineeringDiscipline]:
        if not discipline_ids:
            return []
        stmt = select(self.model).where(self.model.id.in_(discipline_ids))
        return self.db.execute(stmt).scalars().all()


class SubjectRepository(BaseRepository[Subject]):
    """Repository for querying Subject entities and discipline associations."""

    def __init__(self, db: Session):
        super().__init__(Subject, db)

    def get_by_id(self, subject_id: uuid.UUID) -> Subject | None:
        stmt = (
            select(self.model)
            .options(selectinload(self.model.discipline_subjects))
            .where(self.model.id == subject_id)
        )
        return self.db.execute(stmt).scalar_one_or_none()

    def get_by_identifier(self, identifier: str) -> Subject | None:
        stripped = identifier.strip().lower()
        if not stripped:
            return None
        stmt = select(self.model).where(func.lower(self.model.identifier) == stripped)
        return self.db.execute(stmt).scalar_one_or_none()

    def _list_stmt(
        self,
        *,
        discipline_id: uuid.UUID | None = None,
        include_inactive: bool = False,
    ) -> Any:
        stmt = select(self.model).options(
            selectinload(self.model.discipline_subjects).selectinload(
                DisciplineSubject.discipline
            )
        )
        if discipline_id is not None:
            stmt = (
                stmt.join(
                    DisciplineSubject,
                    DisciplineSubject.subject_id == self.model.id,
                )
                .where(DisciplineSubject.discipline_id == discipline_id)
                .order_by(
                    DisciplineSubject.order_index.asc(),
                    self.model.name.asc(),
                    self.model.id.asc(),
                )
            )
        else:
            stmt = stmt.order_by(self.model.name.asc(), self.model.id.asc())

        if not include_inactive:
            stmt = stmt.where(self.model.is_active.is_(True))
        return stmt

    def list_all(
        self,
        *,
        discipline_id: uuid.UUID | None = None,
        include_inactive: bool = False,
    ) -> Sequence[Subject]:
        stmt = self._list_stmt(
            discipline_id=discipline_id, include_inactive=include_inactive
        )
        return self.db.execute(stmt).scalars().all()

    def list_paginated(
        self,
        *,
        discipline_id: uuid.UUID | None = None,
        include_inactive: bool = False,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[Sequence[Subject], int]:
        EngineeringDisciplineRepository._validate_pagination(limit, offset)
        base_stmt = self._list_stmt(
            discipline_id=discipline_id, include_inactive=include_inactive
        )
        count_stmt = select(self.model.id)
        if discipline_id is not None:
            count_stmt = count_stmt.join(
                DisciplineSubject,
                DisciplineSubject.subject_id == self.model.id,
            ).where(DisciplineSubject.discipline_id == discipline_id)
        if not include_inactive:
            count_stmt = count_stmt.where(self.model.is_active.is_(True))

        total = (
            self.db.execute(
                select(func.count()).select_from(count_stmt.subquery())
            ).scalar_one()
            or 0
        )
        rows = self.db.execute(base_stmt.limit(limit).offset(offset)).scalars().all()
        return rows, int(total)


class TopicRepository(BaseRepository[Topic]):
    """Repository for querying Topic entities, prerequisites, skills, and objectives."""

    def __init__(self, db: Session):
        super().__init__(Topic, db)

    def get_by_id(self, topic_id: uuid.UUID) -> Topic | None:
        stmt = (
            select(self.model)
            .options(
                selectinload(self.model.subject),
                selectinload(self.model.topic_skills).selectinload(TopicSkill.skill),
                selectinload(self.model.learning_objectives).selectinload(
                    LearningObjective.competency
                ),
                selectinload(self.model.prerequisite_links).selectinload(
                    TopicPrerequisite.prerequisite_topic
                ),
            )
            .where(self.model.id == topic_id)
        )
        return self.db.execute(stmt).scalar_one_or_none()

    def get_by_subject_and_identifier(
        self, subject_id: uuid.UUID, identifier: str
    ) -> Topic | None:
        stripped = identifier.strip().lower()
        if not stripped:
            return None
        stmt = select(self.model).where(
            self.model.subject_id == subject_id,
            func.lower(self.model.identifier) == stripped,
        )
        return self.db.execute(stmt).scalar_one_or_none()

    def _list_stmt(
        self,
        *,
        discipline_id: uuid.UUID | None = None,
        subject_id: uuid.UUID | None = None,
        skill_id: uuid.UUID | None = None,
        include_inactive: bool = False,
    ) -> Any:
        stmt = (
            select(self.model)
            .join(Subject, Subject.id == self.model.subject_id)
            .options(selectinload(self.model.subject))
        )

        if discipline_id is not None:
            disc_subj_subq = select(DisciplineSubject.subject_id).where(
                DisciplineSubject.discipline_id == discipline_id
            )
            stmt = stmt.where(self.model.subject_id.in_(disc_subj_subq))

        if subject_id is not None:
            stmt = stmt.where(self.model.subject_id == subject_id)

        if skill_id is not None:
            skill_topic_subq = select(TopicSkill.topic_id).where(
                TopicSkill.skill_id == skill_id
            )
            stmt = stmt.where(self.model.id.in_(skill_topic_subq))

        if not include_inactive:
            stmt = stmt.where(
                self.model.is_active.is_(True),
                Subject.is_active.is_(True),
            )

        return stmt.order_by(
            self.model.order_index.asc(),
            self.model.name.asc(),
            self.model.id.asc(),
        )

    def list_all(
        self,
        *,
        discipline_id: uuid.UUID | None = None,
        subject_id: uuid.UUID | None = None,
        skill_id: uuid.UUID | None = None,
        include_inactive: bool = False,
    ) -> Sequence[Topic]:
        stmt = self._list_stmt(
            discipline_id=discipline_id,
            subject_id=subject_id,
            skill_id=skill_id,
            include_inactive=include_inactive,
        )
        return self.db.execute(stmt).scalars().all()

    def list_paginated(
        self,
        *,
        discipline_id: uuid.UUID | None = None,
        subject_id: uuid.UUID | None = None,
        skill_id: uuid.UUID | None = None,
        include_inactive: bool = False,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[Sequence[Topic], int]:
        EngineeringDisciplineRepository._validate_pagination(limit, offset)
        base_stmt = self._list_stmt(
            discipline_id=discipline_id,
            subject_id=subject_id,
            skill_id=skill_id,
            include_inactive=include_inactive,
        )
        total = (
            self.db.execute(
                select(func.count()).select_from(base_stmt.subquery())
            ).scalar_one()
            or 0
        )
        rows = self.db.execute(base_stmt.limit(limit).offset(offset)).scalars().all()
        return rows, int(total)

    def get_prerequisite_link(
        self, topic_id: uuid.UUID, prerequisite_topic_id: uuid.UUID
    ) -> TopicPrerequisite | None:
        stmt = select(TopicPrerequisite).where(
            TopicPrerequisite.topic_id == topic_id,
            TopicPrerequisite.prerequisite_topic_id == prerequisite_topic_id,
        )
        return self.db.execute(stmt).scalar_one_or_none()

    def list_prerequisites(
        self, topic_id: uuid.UUID, *, include_inactive: bool = False
    ) -> Sequence[TopicPrerequisite]:
        stmt = (
            select(TopicPrerequisite)
            .join(
                Topic,
                Topic.id == TopicPrerequisite.prerequisite_topic_id,
            )
            .options(
                selectinload(TopicPrerequisite.prerequisite_topic).selectinload(
                    Topic.subject
                )
            )
            .where(TopicPrerequisite.topic_id == topic_id)
            .order_by(Topic.order_index.asc(), Topic.name.asc())
        )
        if not include_inactive:
            stmt = stmt.where(Topic.is_active.is_(True))
        return self.db.execute(stmt).scalars().all()

    def list_prerequisite_edges(self) -> Sequence[tuple[uuid.UUID, uuid.UUID]]:
        stmt = select(
            TopicPrerequisite.topic_id, TopicPrerequisite.prerequisite_topic_id
        )
        return [(row[0], row[1]) for row in self.db.execute(stmt).all()]
