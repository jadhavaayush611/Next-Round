import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import ColumnElement, func, or_, select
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

    def _list_stmt(
        self, *, include_inactive: bool = False, search: str | None = None
    ) -> Any:
        clauses: list[ColumnElement[bool]] = []
        if not include_inactive:
            clauses.append(EngineeringDiscipline.is_active.is_(True))
        if search:
            stripped = search.strip()
            if stripped:
                pattern = f"%{stripped}%"
                clauses.append(
                    or_(
                        EngineeringDiscipline.identifier.ilike(pattern),
                        EngineeringDiscipline.name.ilike(pattern),
                        EngineeringDiscipline.description.ilike(pattern),
                    )
                )
        return (
            select(EngineeringDiscipline)
            .where(*clauses)
            .order_by(
                EngineeringDiscipline.name.asc(),
                EngineeringDiscipline.id.asc(),
            )
        )

    def list_all(
        self, *, include_inactive: bool = False, search: str | None = None
    ) -> Sequence[EngineeringDiscipline]:
        return (
            self.db.execute(
                self._list_stmt(include_inactive=include_inactive, search=search)
            )
            .scalars()
            .all()
        )

    def list_paginated(
        self,
        *,
        include_inactive: bool = False,
        search: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[Sequence[EngineeringDiscipline], int]:
        self._validate_pagination(limit, offset)
        base_stmt = self._list_stmt(include_inactive=include_inactive, search=search)
        total = int(
            self.db.execute(
                select(func.count()).select_from(base_stmt.subquery())
            ).scalar()
            or 0
        )
        rows = self.db.execute(base_stmt.limit(limit).offset(offset)).scalars().all()
        return rows, total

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
            select(Subject)
            .options(
                selectinload(Subject.discipline_subjects).selectinload(
                    DisciplineSubject.discipline
                )
            )
            .where(Subject.id == subject_id)
        )
        return self.db.execute(stmt).scalar_one_or_none()

    def get_by_identifier(self, identifier: str) -> Subject | None:
        stripped = identifier.strip().lower()
        if not stripped:
            return None
        stmt = select(Subject).where(func.lower(Subject.identifier) == stripped)
        return self.db.execute(stmt).scalar_one_or_none()

    def get_discipline_subject_link(
        self, discipline_id: uuid.UUID, subject_id: uuid.UUID
    ) -> DisciplineSubject | None:
        stmt = select(DisciplineSubject).where(
            DisciplineSubject.discipline_id == discipline_id,
            DisciplineSubject.subject_id == subject_id,
        )
        return self.db.execute(stmt).scalar_one_or_none()

    def _list_stmt(
        self,
        *,
        discipline_id: uuid.UUID | None = None,
        include_inactive: bool = False,
        search: str | None = None,
    ) -> Any:
        stmt = select(Subject).options(
            selectinload(Subject.discipline_subjects).selectinload(
                DisciplineSubject.discipline
            )
        )
        if discipline_id is not None:
            stmt = (
                stmt.join(
                    DisciplineSubject,
                    DisciplineSubject.subject_id == Subject.id,
                )
                .where(DisciplineSubject.discipline_id == discipline_id)
                .order_by(
                    DisciplineSubject.order_index.asc(),
                    Subject.name.asc(),
                    Subject.id.asc(),
                )
            )
        else:
            stmt = stmt.order_by(Subject.name.asc(), Subject.id.asc())

        if not include_inactive:
            stmt = stmt.where(Subject.is_active.is_(True))
        if search:
            stripped = search.strip()
            if stripped:
                pattern = f"%{stripped}%"
                stmt = stmt.where(
                    or_(
                        Subject.identifier.ilike(pattern),
                        Subject.name.ilike(pattern),
                        Subject.description.ilike(pattern),
                    )
                )
        return stmt

    def list_all(
        self,
        *,
        discipline_id: uuid.UUID | None = None,
        include_inactive: bool = False,
        search: str | None = None,
    ) -> Sequence[Subject]:
        stmt = self._list_stmt(
            discipline_id=discipline_id,
            include_inactive=include_inactive,
            search=search,
        )
        return self.db.execute(stmt).scalars().all()

    def list_paginated(
        self,
        *,
        discipline_id: uuid.UUID | None = None,
        include_inactive: bool = False,
        search: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[Sequence[Subject], int]:
        EngineeringDisciplineRepository._validate_pagination(limit, offset)
        base_stmt = self._list_stmt(
            discipline_id=discipline_id,
            include_inactive=include_inactive,
            search=search,
        )
        count_stmt = select(Subject.id)
        if discipline_id is not None:
            count_stmt = count_stmt.join(
                DisciplineSubject,
                DisciplineSubject.subject_id == Subject.id,
            ).where(DisciplineSubject.discipline_id == discipline_id)
        if not include_inactive:
            count_stmt = count_stmt.where(Subject.is_active.is_(True))
        if search:
            stripped = search.strip()
            if stripped:
                pattern = f"%{stripped}%"
                count_stmt = count_stmt.where(
                    or_(
                        Subject.identifier.ilike(pattern),
                        Subject.name.ilike(pattern),
                        Subject.description.ilike(pattern),
                    )
                )

        total = int(
            self.db.execute(
                select(func.count()).select_from(count_stmt.subquery())
            ).scalar()
            or 0
        )
        rows = self.db.execute(base_stmt.limit(limit).offset(offset)).scalars().all()
        return rows, total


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
        search: str | None = None,
    ) -> Any:
        stmt = (
            select(Topic)
            .join(Subject, Subject.id == Topic.subject_id)
            .options(selectinload(Topic.subject))
        )

        if discipline_id is not None:
            disc_subj_subq = select(DisciplineSubject.subject_id).where(
                DisciplineSubject.discipline_id == discipline_id
            )
            stmt = stmt.where(Topic.subject_id.in_(disc_subj_subq))

        if subject_id is not None:
            stmt = stmt.where(Topic.subject_id == subject_id)

        if skill_id is not None:
            skill_topic_subq = select(TopicSkill.topic_id).where(
                TopicSkill.skill_id == skill_id
            )
            stmt = stmt.where(Topic.id.in_(skill_topic_subq))

        if not include_inactive:
            stmt = stmt.where(
                Topic.is_active.is_(True),
                Subject.is_active.is_(True),
            )

        if search:
            stripped = search.strip()
            if stripped:
                pattern = f"%{stripped}%"
                stmt = stmt.where(
                    or_(
                        Topic.identifier.ilike(pattern),
                        Topic.name.ilike(pattern),
                        Topic.description.ilike(pattern),
                    )
                )

        return stmt.order_by(
            Topic.order_index.asc(),
            Topic.name.asc(),
            Topic.id.asc(),
        )

    def list_all(
        self,
        *,
        discipline_id: uuid.UUID | None = None,
        subject_id: uuid.UUID | None = None,
        skill_id: uuid.UUID | None = None,
        include_inactive: bool = False,
        search: str | None = None,
    ) -> Sequence[Topic]:
        stmt = self._list_stmt(
            discipline_id=discipline_id,
            subject_id=subject_id,
            skill_id=skill_id,
            include_inactive=include_inactive,
            search=search,
        )
        return self.db.execute(stmt).scalars().all()

    def list_paginated(
        self,
        *,
        discipline_id: uuid.UUID | None = None,
        subject_id: uuid.UUID | None = None,
        skill_id: uuid.UUID | None = None,
        include_inactive: bool = False,
        search: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[Sequence[Topic], int]:
        EngineeringDisciplineRepository._validate_pagination(limit, offset)
        base_stmt = self._list_stmt(
            discipline_id=discipline_id,
            subject_id=subject_id,
            skill_id=skill_id,
            include_inactive=include_inactive,
            search=search,
        )
        total = int(
            self.db.execute(
                select(func.count()).select_from(base_stmt.subquery())
            ).scalar()
            or 0
        )
        rows = self.db.execute(base_stmt.limit(limit).offset(offset)).scalars().all()
        return rows, total

    def get_topic_skill_link(
        self, topic_id: uuid.UUID, skill_id: uuid.UUID
    ) -> TopicSkill | None:
        stmt = select(TopicSkill).where(
            TopicSkill.topic_id == topic_id,
            TopicSkill.skill_id == skill_id,
        )
        return self.db.execute(stmt).scalar_one_or_none()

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


class LearningObjectiveRepository(BaseRepository[LearningObjective]):
    """Repository for querying and persisting LearningObjective entities."""

    def __init__(self, db: Session):
        super().__init__(LearningObjective, db)

    def get_by_id(self, objective_id: uuid.UUID) -> LearningObjective | None:
        stmt = (
            select(LearningObjective)
            .options(
                selectinload(LearningObjective.topic),
                selectinload(LearningObjective.competency),
            )
            .where(LearningObjective.id == objective_id)
        )
        return self.db.execute(stmt).scalar_one_or_none()

    def get_by_identifier(self, identifier: str) -> LearningObjective | None:
        stripped = identifier.strip().lower()
        if not stripped:
            return None
        stmt = select(LearningObjective).where(
            func.lower(LearningObjective.identifier) == stripped
        )
        return self.db.execute(stmt).scalar_one_or_none()

    def list_paginated(
        self,
        *,
        topic_id: uuid.UUID | None = None,
        competency_id: uuid.UUID | None = None,
        include_inactive: bool = False,
        search: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[Sequence[LearningObjective], int]:
        EngineeringDisciplineRepository._validate_pagination(limit, offset)
        clauses: list[ColumnElement[bool]] = []
        if topic_id is not None:
            clauses.append(LearningObjective.topic_id == topic_id)
        if competency_id is not None:
            clauses.append(LearningObjective.competency_id == competency_id)
        if not include_inactive:
            clauses.append(LearningObjective.is_active.is_(True))
        if search:
            stripped = search.strip()
            if stripped:
                pattern = f"%{stripped}%"
                clauses.append(
                    or_(
                        LearningObjective.identifier.ilike(pattern),
                        LearningObjective.title.ilike(pattern),
                        LearningObjective.description.ilike(pattern),
                    )
                )

        base_stmt = select(LearningObjective).where(*clauses)
        total = int(
            self.db.execute(
                select(func.count()).select_from(base_stmt.subquery())
            ).scalar()
            or 0
        )
        rows = (
            self.db.execute(
                base_stmt.order_by(
                    LearningObjective.identifier.asc(),
                    LearningObjective.id.asc(),
                )
                .limit(limit)
                .offset(offset)
            )
            .scalars()
            .all()
        )
        return rows, total
