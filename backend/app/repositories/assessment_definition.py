import uuid
from collections.abc import Sequence

from sqlalchemy import ColumnElement, Subquery, func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.models.assessment_definition import (
    AssessmentDefinition,
    AssessmentDifficulty,
    AssessmentStatus,
    AssessmentType,
)
from app.models.assessment_task import AssessmentTask
from app.models.competency import Competency
from app.repositories.base import BaseRepository


class AssessmentDefinitionRepository(BaseRepository[AssessmentDefinition]):
    """Repository for querying, versioning, and persisting AssessmentDefinition entities."""

    def __init__(self, db: Session):
        super().__init__(AssessmentDefinition, db)

    def get_by_id(self, definition_id: uuid.UUID) -> AssessmentDefinition | None:
        """Fetch definition by UUID with tasks, competencies, and rubrics loaded."""
        stmt = (
            select(self.model)
            .options(
                selectinload(self.model.tasks)
                .selectinload(AssessmentTask.competency)
                .selectinload(Competency.skill),
                selectinload(self.model.tasks).selectinload(AssessmentTask.rubric),
            )
            .where(self.model.id == definition_id)
        )
        return self.db.execute(stmt).scalar_one_or_none()

    def get_by_identifier_and_version(
        self, identifier: str, version: int
    ) -> AssessmentDefinition | None:
        """Fetch an exact version record for a given assessment identifier."""
        stmt = (
            select(self.model)
            .options(
                selectinload(self.model.tasks)
                .selectinload(AssessmentTask.competency)
                .selectinload(Competency.skill),
                selectinload(self.model.tasks).selectinload(AssessmentTask.rubric),
            )
            .where(
                self.model.identifier == identifier,
                self.model.version == version,
            )
        )
        return self.db.execute(stmt).scalar_one_or_none()

    def get_latest_published(self, identifier: str) -> AssessmentDefinition | None:
        """Fetch the latest published version of a specific assessment identifier."""
        stmt = (
            select(self.model)
            .options(
                selectinload(self.model.tasks)
                .selectinload(AssessmentTask.competency)
                .selectinload(Competency.skill),
                selectinload(self.model.tasks).selectinload(AssessmentTask.rubric),
            )
            .where(
                self.model.identifier == identifier,
                self.model.status == AssessmentStatus.PUBLISHED,
            )
            .order_by(self.model.version.desc())
        )
        return self.db.execute(stmt).scalars().first()

    def get_max_version(self, identifier: str) -> int:
        """Query the current maximum version number for an assessment identifier."""
        stmt = select(func.max(self.model.version)).where(
            self.model.identifier == identifier
        )
        res = self.db.execute(stmt).scalar()
        return res if res is not None else 0

    def _latest_published_subquery(self) -> Subquery:
        """Build subquery selecting each identifier's latest published version."""
        return (
            select(
                AssessmentDefinition.identifier.label("sub_identifier"),
                func.max(AssessmentDefinition.version).label("max_version"),
            )
            .where(AssessmentDefinition.status == AssessmentStatus.PUBLISHED)
            .group_by(AssessmentDefinition.identifier)
            .subquery()
        )

    def _latest_published_filter_clauses(
        self,
        assessment_type: AssessmentType | None = None,
        difficulty: AssessmentDifficulty | None = None,
        skill_id: uuid.UUID | None = None,
        search: str | None = None,
    ) -> list[ColumnElement[bool]]:
        """Build filtered latest-published AssessmentDefinition WHERE clauses."""
        clauses: list[ColumnElement[bool]] = [
            AssessmentDefinition.status == AssessmentStatus.PUBLISHED
        ]
        if assessment_type is not None:
            clauses.append(AssessmentDefinition.assessment_type == assessment_type)
        if difficulty is not None:
            clauses.append(AssessmentDefinition.difficulty == difficulty)
        if skill_id is not None:
            clauses.append(
                AssessmentDefinition.tasks.any(
                    AssessmentTask.competency.has(Competency.skill_id == skill_id)
                )
            )
        if search:
            pattern = f"%{search.strip()}%"
            clauses.append(
                or_(
                    AssessmentDefinition.title.ilike(pattern),
                    AssessmentDefinition.description.ilike(pattern),
                )
            )
        return clauses

    def list_latest_published(
        self,
        assessment_type: AssessmentType | None = None,
        difficulty: AssessmentDifficulty | None = None,
        skill_id: uuid.UUID | None = None,
        search: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[Sequence[AssessmentDefinition], int]:
        """
        List distinct assessments resolving strictly to each identifier's latest published version.
        Guarantees that multiple historical versions of the same assessment are never duplicated.
        Returns (items, total_count).
        """
        subq = self._latest_published_subquery()
        clauses = self._latest_published_filter_clauses(
            assessment_type=assessment_type,
            difficulty=difficulty,
            skill_id=skill_id,
            search=search,
        )
        stmt = (
            select(AssessmentDefinition)
            .join(
                subq,
                (AssessmentDefinition.identifier == subq.c.sub_identifier)
                & (AssessmentDefinition.version == subq.c.max_version),
            )
            .where(*clauses)
        )

        count_stmt = select(func.count()).select_from(stmt.subquery())
        total = int(self.db.execute(count_stmt).scalar() or 0)

        stmt = (
            stmt.options(
                selectinload(AssessmentDefinition.tasks)
                .selectinload(AssessmentTask.competency)
                .selectinload(Competency.skill),
            )
            .order_by(
                AssessmentDefinition.title.asc(),
                AssessmentDefinition.identifier.asc(),
            )
            .offset(offset)
            .limit(limit)
        )

        items = self.db.execute(stmt).scalars().all()
        return items, total

    def list_latest_published_with_task_counts(
        self,
        assessment_type: AssessmentType | None = None,
        difficulty: AssessmentDifficulty | None = None,
        skill_id: uuid.UUID | None = None,
        search: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[tuple[AssessmentDefinition, int]], int]:
        """
        List latest published assessments with grouped task counts without loading
        full task, competency, or skill graphs.
        """
        subq = self._latest_published_subquery()
        clauses = self._latest_published_filter_clauses(
            assessment_type=assessment_type,
            difficulty=difficulty,
            skill_id=skill_id,
            search=search,
        )
        base_stmt = (
            select(AssessmentDefinition)
            .join(
                subq,
                (AssessmentDefinition.identifier == subq.c.sub_identifier)
                & (AssessmentDefinition.version == subq.c.max_version),
            )
            .where(*clauses)
        )

        count_stmt = select(func.count()).select_from(base_stmt.subquery())
        total = self.db.execute(count_stmt).scalar() or 0

        task_count_subq = (
            select(
                AssessmentTask.assessment_definition_id.label("def_id"),
                func.count(AssessmentTask.id).label("task_count"),
            )
            .group_by(AssessmentTask.assessment_definition_id)
            .subquery()
        )

        filtered_ids_subq = base_stmt.with_only_columns(self.model.id).subquery()
        rows_stmt = (
            select(
                self.model,
                func.coalesce(task_count_subq.c.task_count, 0).label("task_count"),
            )
            .outerjoin(
                task_count_subq,
                task_count_subq.c.def_id == self.model.id,
            )
            .where(self.model.id.in_(select(filtered_ids_subq.c.id)))
            .order_by(self.model.title.asc(), self.model.identifier.asc())
            .offset(offset)
            .limit(limit)
        )

        rows = [
            (definition, int(task_count))
            for definition, task_count in self.db.execute(rows_stmt).all()
        ]
        return rows, total

    def list_all_with_task_counts(
        self,
        identifier: str | None = None,
        status: AssessmentStatus | None = None,
        assessment_type: AssessmentType | None = None,
        difficulty: AssessmentDifficulty | None = None,
        skill_id: uuid.UUID | None = None,
        search: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[tuple[AssessmentDefinition, int]], int]:
        """
        List all assessment definition versions (DRAFT, PUBLISHED, DEPRECATED) with
        grouped task counts for admin authoring, without loading full task/rubric graphs.
        """
        base_stmt = select(self.model)
        if identifier is not None:
            stripped_ident = identifier.strip()
            if stripped_ident:
                base_stmt = base_stmt.where(self.model.identifier == stripped_ident)
        if status is not None:
            base_stmt = base_stmt.where(self.model.status == status)
        if assessment_type is not None:
            base_stmt = base_stmt.where(self.model.assessment_type == assessment_type)
        if difficulty is not None:
            base_stmt = base_stmt.where(self.model.difficulty == difficulty)
        if skill_id is not None:
            base_stmt = base_stmt.where(
                self.model.tasks.any(
                    AssessmentTask.competency.has(Competency.skill_id == skill_id)
                )
            )
        if search:
            stripped_search = search.strip()
            if stripped_search:
                pattern = f"%{stripped_search}%"
                base_stmt = base_stmt.where(
                    or_(
                        self.model.identifier.ilike(pattern),
                        self.model.title.ilike(pattern),
                        self.model.description.ilike(pattern),
                    )
                )

        count_stmt = select(func.count()).select_from(base_stmt.subquery())
        total = self.db.execute(count_stmt).scalar() or 0

        task_count_subq = (
            select(
                AssessmentTask.assessment_definition_id.label("def_id"),
                func.count(AssessmentTask.id).label("task_count"),
            )
            .group_by(AssessmentTask.assessment_definition_id)
            .subquery()
        )

        filtered_ids_subq = base_stmt.with_only_columns(self.model.id).subquery()
        rows_stmt = (
            select(
                self.model,
                func.coalesce(task_count_subq.c.task_count, 0).label("task_count"),
            )
            .outerjoin(
                task_count_subq,
                task_count_subq.c.def_id == self.model.id,
            )
            .where(self.model.id.in_(select(filtered_ids_subq.c.id)))
            .order_by(
                self.model.identifier.asc(),
                self.model.version.desc(),
                self.model.id.asc(),
            )
            .offset(offset)
            .limit(limit)
        )

        rows = [
            (definition, int(task_count))
            for definition, task_count in self.db.execute(rows_stmt).all()
        ]
        return rows, total

    def list_latest_published_for_skills(
        self, skill_ids: set[uuid.UUID]
    ) -> Sequence[AssessmentDefinition]:
        """
        Fetch all latest PUBLISHED assessment definitions that contain at least one
        task linked to an active Competency for any of the given canonical skill_ids.
        Eagerly loads tasks -> competency -> skill without loading private rubrics.
        """
        if not skill_ids:
            return []

        subq = (
            select(
                self.model.identifier.label("sub_identifier"),
                func.max(self.model.version).label("max_version"),
            )
            .where(self.model.status == AssessmentStatus.PUBLISHED)
            .group_by(self.model.identifier)
            .subquery()
        )

        stmt = (
            select(self.model)
            .join(
                subq,
                (self.model.identifier == subq.c.sub_identifier)
                & (self.model.version == subq.c.max_version),
            )
            .where(
                self.model.status == AssessmentStatus.PUBLISHED,
                self.model.tasks.any(
                    AssessmentTask.competency.has(
                        Competency.skill_id.in_(skill_ids)
                        & Competency.is_active.is_(True)
                    )
                ),
            )
            .options(
                selectinload(self.model.tasks)
                .selectinload(AssessmentTask.competency)
                .selectinload(Competency.skill),
            )
            .order_by(self.model.identifier.asc(), self.model.version.desc())
        )
        return self.db.execute(stmt).scalars().all()
