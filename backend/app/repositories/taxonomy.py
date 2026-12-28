import uuid
from collections.abc import Sequence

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

    def list_all(
        self, *, include_inactive: bool = False
    ) -> Sequence[EngineeringDiscipline]:
        stmt = select(self.model).order_by(self.model.name.asc())
        if not include_inactive:
            stmt = stmt.where(self.model.is_active.is_(True))
        return self.db.execute(stmt).scalars().all()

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

    def list_all(
        self,
        *,
        discipline_id: uuid.UUID | None = None,
        include_inactive: bool = False,
    ) -> Sequence[Subject]:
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
                .order_by(DisciplineSubject.order_index.asc(), self.model.name.asc())
            )
        else:
            stmt = stmt.order_by(self.model.name.asc())

        if not include_inactive:
            stmt = stmt.where(self.model.is_active.is_(True))

        return self.db.execute(stmt).scalars().all()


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

    def list_all(
        self,
        *,
        discipline_id: uuid.UUID | None = None,
        subject_id: uuid.UUID | None = None,
        skill_id: uuid.UUID | None = None,
        include_inactive: bool = False,
    ) -> Sequence[Topic]:
        stmt = select(self.model).options(selectinload(self.model.subject)).distinct()

        if discipline_id is not None:
            stmt = stmt.join(
                DisciplineSubject,
                DisciplineSubject.subject_id == self.model.subject_id,
            ).where(DisciplineSubject.discipline_id == discipline_id)

        if subject_id is not None:
            stmt = stmt.where(self.model.subject_id == subject_id)

        if skill_id is not None:
            stmt = stmt.join(
                TopicSkill,
                TopicSkill.topic_id == self.model.id,
            ).where(TopicSkill.skill_id == skill_id)

        if not include_inactive:
            stmt = stmt.where(self.model.is_active.is_(True))

        stmt = stmt.order_by(self.model.order_index.asc(), self.model.name.asc())
        return self.db.execute(stmt).scalars().all()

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
