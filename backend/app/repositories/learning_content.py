import uuid
from collections.abc import Sequence

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.models.learning_content import (
    ContentStatus,
    ExternalAccessType,
    ExternalResource,
    ExternalResourceTopic,
    ExternalResourceType,
    LearningDifficulty,
    ResourceAvailabilityStatus,
    StudyMaterial,
    StudyMaterialType,
)
from app.models.taxonomy import (
    DisciplineSubject,
    LearningObjective,
    Subject,
    Topic,
    TopicSkill,
)
from app.repositories.base import BaseRepository


class StudyMaterialRepository(BaseRepository[StudyMaterial]):
    """Repository for querying and persisting versioned StudyMaterial records."""

    def __init__(self, db: Session):
        super().__init__(StudyMaterial, db)

    def get_by_id(self, material_id: uuid.UUID) -> StudyMaterial | None:
        stmt = (
            select(self.model)
            .options(
                selectinload(self.model.topic).selectinload(Topic.subject),
                selectinload(self.model.learning_objective),
            )
            .where(self.model.id == material_id)
        )
        return self.db.execute(stmt).scalar_one_or_none()

    def get_by_identifier_and_version(
        self, identifier: str, version: int
    ) -> StudyMaterial | None:
        cleaned = identifier.strip().lower()
        if not cleaned:
            return None
        stmt = (
            select(self.model)
            .options(
                selectinload(self.model.topic).selectinload(Topic.subject),
                selectinload(self.model.learning_objective),
            )
            .where(
                func.lower(self.model.identifier) == cleaned,
                self.model.version == version,
            )
        )
        return self.db.execute(stmt).scalar_one_or_none()

    def get_latest_published(self, identifier: str) -> StudyMaterial | None:
        cleaned = identifier.strip().lower()
        if not cleaned:
            return None
        stmt = (
            select(self.model)
            .options(
                selectinload(self.model.topic).selectinload(Topic.subject),
                selectinload(self.model.learning_objective),
            )
            .where(
                func.lower(self.model.identifier) == cleaned,
                self.model.status == ContentStatus.PUBLISHED,
            )
            .order_by(self.model.version.desc())
        )
        return self.db.execute(stmt).scalars().first()

    def get_max_version(self, identifier: str) -> int:
        cleaned = identifier.strip().lower()
        stmt = select(func.max(self.model.version)).where(
            func.lower(self.model.identifier) == cleaned
        )
        res = self.db.execute(stmt).scalar_one_or_none()
        return res if res is not None else 0

    def list_latest_published(
        self,
        *,
        discipline_id: uuid.UUID | None = None,
        subject_id: uuid.UUID | None = None,
        topic_id: uuid.UUID | None = None,
        learning_objective_id: uuid.UUID | None = None,
        skill_id: uuid.UUID | None = None,
        material_type: StudyMaterialType | None = None,
        difficulty: LearningDifficulty | None = None,
        search: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[Sequence[StudyMaterial], int]:
        """
        List latest PUBLISHED StudyMaterial version per identifier,
        excluding materials linked to inactive Topics, Subjects, or LearningObjectives.
        """
        latest_pub_subq = (
            select(
                self.model.identifier.label("sub_identifier"),
                func.max(self.model.version).label("max_version"),
            )
            .where(self.model.status == ContentStatus.PUBLISHED)
            .group_by(self.model.identifier)
            .subquery()
        )

        stmt = (
            select(self.model)
            .join(
                latest_pub_subq,
                and_(
                    self.model.identifier == latest_pub_subq.c.sub_identifier,
                    self.model.version == latest_pub_subq.c.max_version,
                ),
            )
            .join(Topic, Topic.id == self.model.topic_id)
            .join(Subject, Subject.id == Topic.subject_id)
            .outerjoin(
                LearningObjective,
                LearningObjective.id == self.model.learning_objective_id,
            )
            .where(
                self.model.status == ContentStatus.PUBLISHED,
                Topic.is_active.is_(True),
                Subject.is_active.is_(True),
                or_(
                    self.model.learning_objective_id.is_(None),
                    LearningObjective.is_active.is_(True),
                ),
            )
        )

        if discipline_id is not None:
            stmt = stmt.join(
                DisciplineSubject,
                DisciplineSubject.subject_id == Subject.id,
            ).where(DisciplineSubject.discipline_id == discipline_id)

        if subject_id is not None:
            stmt = stmt.where(Topic.subject_id == subject_id)

        if topic_id is not None:
            stmt = stmt.where(self.model.topic_id == topic_id)

        if learning_objective_id is not None:
            stmt = stmt.where(self.model.learning_objective_id == learning_objective_id)

        if skill_id is not None:
            stmt = stmt.join(
                TopicSkill,
                TopicSkill.topic_id == Topic.id,
            ).where(TopicSkill.skill_id == skill_id)

        if material_type is not None:
            stmt = stmt.where(self.model.material_type == material_type)

        if difficulty is not None:
            stmt = stmt.where(self.model.difficulty == difficulty)

        if search is not None and search.strip():
            term = f"%{search.strip()}%"
            stmt = stmt.where(
                or_(
                    self.model.title.ilike(term),
                    self.model.summary.ilike(term),
                )
            )

        distinct_subq = stmt.with_only_columns(self.model.id).distinct().subquery()
        total = self.db.execute(
            select(func.count()).select_from(distinct_subq)
        ).scalar_one()

        ordered_stmt = (
            stmt.options(
                selectinload(self.model.topic).selectinload(Topic.subject),
                selectinload(self.model.learning_objective),
            )
            .distinct()
            .order_by(
                self.model.order_index.asc(),
                self.model.title.asc(),
                self.model.identifier.asc(),
            )
            .offset(offset)
            .limit(limit)
        )
        items = self.db.execute(ordered_stmt).scalars().all()
        return items, total


class ExternalResourceRepository(BaseRepository[ExternalResource]):
    """Repository for querying and persisting ExternalResource entities and topic links."""

    def __init__(self, db: Session):
        super().__init__(ExternalResource, db)

    def get_by_id(self, resource_id: uuid.UUID) -> ExternalResource | None:
        stmt = (
            select(self.model)
            .options(
                selectinload(self.model.topic_links)
                .selectinload(ExternalResourceTopic.topic)
                .selectinload(Topic.subject),
                selectinload(self.model.topic_links).selectinload(
                    ExternalResourceTopic.learning_objective
                ),
            )
            .where(self.model.id == resource_id)
        )
        return self.db.execute(stmt).scalar_one_or_none()

    def get_by_normalized_url(self, normalized_url: str) -> ExternalResource | None:
        stmt = select(self.model).where(self.model.normalized_url == normalized_url)
        return self.db.execute(stmt).scalar_one_or_none()

    def list_published(
        self,
        *,
        discipline_id: uuid.UUID | None = None,
        subject_id: uuid.UUID | None = None,
        topic_id: uuid.UUID | None = None,
        learning_objective_id: uuid.UUID | None = None,
        skill_id: uuid.UUID | None = None,
        resource_type: ExternalResourceType | None = None,
        access_type: ExternalAccessType | None = None,
        difficulty: LearningDifficulty | None = None,
        availability_status: ResourceAvailabilityStatus | None = None,
        search: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[Sequence[ExternalResource], int]:
        """
        List PUBLISHED ExternalResources linked to at least one active Topic/Subject
        (and active LearningObjective when objective-scoped), with conjunctive filters.
        """
        stmt = (
            select(self.model)
            .join(
                ExternalResourceTopic,
                ExternalResourceTopic.external_resource_id == self.model.id,
            )
            .join(Topic, Topic.id == ExternalResourceTopic.topic_id)
            .join(Subject, Subject.id == Topic.subject_id)
            .outerjoin(
                LearningObjective,
                LearningObjective.id == ExternalResourceTopic.learning_objective_id,
            )
            .where(
                self.model.status == ContentStatus.PUBLISHED,
                Topic.is_active.is_(True),
                Subject.is_active.is_(True),
                or_(
                    ExternalResourceTopic.learning_objective_id.is_(None),
                    LearningObjective.is_active.is_(True),
                ),
            )
        )

        if discipline_id is not None:
            stmt = stmt.join(
                DisciplineSubject,
                DisciplineSubject.subject_id == Subject.id,
            ).where(DisciplineSubject.discipline_id == discipline_id)

        if subject_id is not None:
            stmt = stmt.where(Topic.subject_id == subject_id)

        if topic_id is not None:
            stmt = stmt.where(ExternalResourceTopic.topic_id == topic_id)

        if learning_objective_id is not None:
            stmt = stmt.where(
                ExternalResourceTopic.learning_objective_id == learning_objective_id
            )

        if skill_id is not None:
            stmt = stmt.join(
                TopicSkill,
                TopicSkill.topic_id == Topic.id,
            ).where(TopicSkill.skill_id == skill_id)

        if resource_type is not None:
            stmt = stmt.where(self.model.resource_type == resource_type)

        if access_type is not None:
            stmt = stmt.where(self.model.access_type == access_type)

        if difficulty is not None:
            stmt = stmt.where(self.model.difficulty == difficulty)

        if availability_status is not None:
            stmt = stmt.where(self.model.availability_status == availability_status)

        if search is not None and search.strip():
            term = f"%{search.strip()}%"
            stmt = stmt.where(
                or_(
                    self.model.title.ilike(term),
                    self.model.description.ilike(term),
                    self.model.provider.ilike(term),
                )
            )

        distinct_subq = stmt.with_only_columns(self.model.id).distinct().subquery()
        total = self.db.execute(
            select(func.count()).select_from(distinct_subq)
        ).scalar_one()

        ordered_stmt = (
            stmt.options(
                selectinload(self.model.topic_links)
                .selectinload(ExternalResourceTopic.topic)
                .selectinload(Topic.subject),
                selectinload(self.model.topic_links).selectinload(
                    ExternalResourceTopic.learning_objective
                ),
            )
            .distinct()
            .order_by(self.model.title.asc(), self.model.id.asc())
            .offset(offset)
            .limit(limit)
        )
        items = self.db.execute(ordered_stmt).scalars().all()
        return items, total
