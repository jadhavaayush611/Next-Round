import uuid
from collections import deque

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.taxonomy import (
    PrerequisiteType,
    Subject,
    Topic,
    TopicPrerequisite,
)
from app.repositories.taxonomy import (
    EngineeringDisciplineRepository,
    SubjectRepository,
    TopicRepository,
)
from app.schemas.taxonomy import (
    CompetencyMappingItem,
    DisciplineLinkSummary,
    DisciplineResponse,
    LearningObjectiveResponse,
    SkillMappingItem,
    SubjectResponse,
    TopicDetailResponse,
    TopicMappingsResponse,
    TopicPrerequisiteResponse,
    TopicSummaryResponse,
)


class TaxonomyError(Exception):
    """Base exception for taxonomy domain operations."""


class TaxonomyNotFoundError(TaxonomyError):
    """Raised when a requested taxonomy entity is missing or inactive."""


class PrerequisiteValidationError(TaxonomyError):
    """Raised when a prerequisite relationship violates domain invariants."""


class PrerequisiteCycleError(PrerequisiteValidationError):
    """Raised when adding a prerequisite would introduce a cycle."""


class TaxonomyService:
    """
    Domain service for querying the multi-discipline engineering taxonomy and
    managing acyclic topic prerequisite relationships.
    """

    def __init__(self, db: Session):
        self.db = db
        self.discipline_repo = EngineeringDisciplineRepository(db)
        self.subject_repo = SubjectRepository(db)
        self.topic_repo = TopicRepository(db)

    def list_disciplines(
        self, *, include_inactive: bool = False
    ) -> list[DisciplineResponse]:
        disciplines = self.discipline_repo.list_all(include_inactive=include_inactive)
        return [DisciplineResponse.model_validate(d) for d in disciplines]

    def list_subjects(
        self,
        *,
        discipline_id: uuid.UUID | None = None,
        include_inactive: bool = False,
    ) -> list[SubjectResponse]:
        if discipline_id is not None:
            discipline = self.discipline_repo.get_by_id(discipline_id)
            if discipline is None or (
                not include_inactive and not discipline.is_active
            ):
                raise TaxonomyNotFoundError(
                    f"Engineering discipline '{discipline_id}' not found."
                )

        subjects = self.subject_repo.list_all(
            discipline_id=discipline_id,
            include_inactive=include_inactive,
        )
        return [
            self._to_subject_response(subject, include_inactive=include_inactive)
            for subject in subjects
        ]

    def list_topics(
        self,
        *,
        discipline_id: uuid.UUID | None = None,
        subject_id: uuid.UUID | None = None,
        skill_id: uuid.UUID | None = None,
        include_inactive: bool = False,
    ) -> list[TopicSummaryResponse]:
        if discipline_id is not None:
            discipline = self.discipline_repo.get_by_id(discipline_id)
            if discipline is None or (
                not include_inactive and not discipline.is_active
            ):
                raise TaxonomyNotFoundError(
                    f"Engineering discipline '{discipline_id}' not found."
                )

        if subject_id is not None:
            subject = self.subject_repo.get_by_id(subject_id)
            if subject is None or (not include_inactive and not subject.is_active):
                raise TaxonomyNotFoundError(f"Subject '{subject_id}' not found.")

        topics = self.topic_repo.list_all(
            discipline_id=discipline_id,
            subject_id=subject_id,
            skill_id=skill_id,
            include_inactive=include_inactive,
        )
        return [
            self._to_topic_summary(topic)
            for topic in topics
            if include_inactive or topic.subject.is_active
        ]

    def get_topic_detail(
        self, topic_id: uuid.UUID, *, include_inactive: bool = False
    ) -> TopicDetailResponse:
        topic = self._get_validated_topic(topic_id, include_inactive=include_inactive)
        skills = self._extract_skill_mappings(topic)
        objectives = [
            LearningObjectiveResponse.model_validate(lo)
            for lo in topic.learning_objectives
            if include_inactive or lo.is_active
        ]
        prereqs = self._get_topic_prerequisites_list(
            topic.id, include_inactive=include_inactive
        )
        return TopicDetailResponse(
            id=topic.id,
            subject_id=topic.subject_id,
            subject_identifier=topic.subject.identifier,
            subject_name=topic.subject.name,
            identifier=topic.identifier,
            name=topic.name,
            description=topic.description,
            order_index=topic.order_index,
            is_active=topic.is_active,
            skills=skills,
            learning_objectives=objectives,
            prerequisites=prereqs,
            created_at=topic.created_at,
            updated_at=topic.updated_at,
        )

    def get_topic_prerequisites(
        self, topic_id: uuid.UUID, *, include_inactive: bool = False
    ) -> list[TopicPrerequisiteResponse]:
        self._get_validated_topic(topic_id, include_inactive=include_inactive)
        return self._get_topic_prerequisites_list(
            topic_id, include_inactive=include_inactive
        )

    def get_topic_mappings(
        self, topic_id: uuid.UUID, *, include_inactive: bool = False
    ) -> TopicMappingsResponse:
        topic = self._get_validated_topic(topic_id, include_inactive=include_inactive)
        skills = self._extract_skill_mappings(topic)

        objectives: list[LearningObjectiveResponse] = []
        competencies: list[CompetencyMappingItem] = []
        seen_competencies: set[uuid.UUID] = set()

        for lo in topic.learning_objectives:
            if not include_inactive and not lo.is_active:
                continue
            objectives.append(LearningObjectiveResponse.model_validate(lo))
            if lo.competency is not None and (
                include_inactive or lo.competency.is_active
            ):
                if lo.competency.id not in seen_competencies:
                    seen_competencies.add(lo.competency.id)
                    competencies.append(
                        CompetencyMappingItem(
                            competency_id=lo.competency.id,
                            identifier=lo.competency.identifier,
                            name=lo.competency.name,
                            description=lo.competency.description,
                            dimension=lo.competency.dimension,
                            skill_id=lo.competency.skill_id,
                            is_active=lo.competency.is_active,
                        )
                    )

        return TopicMappingsResponse(
            topic_id=topic.id,
            skills=skills,
            competencies=competencies,
            learning_objectives=objectives,
        )

    def add_topic_prerequisite(
        self,
        topic_id: uuid.UUID,
        prerequisite_topic_id: uuid.UUID,
        relationship_type: PrerequisiteType = PrerequisiteType.REQUIRED,
        *,
        commit: bool = True,
    ) -> TopicPrerequisite:
        """
        Add a directed prerequisite edge (topic_id requires prerequisite_topic_id),
        enforcing no self-references, no duplicates, and DAG acyclicity.
        """
        if topic_id == prerequisite_topic_id:
            raise PrerequisiteValidationError(
                "A topic cannot be a prerequisite of itself."
            )

        topic = self.topic_repo.get_by_id(topic_id)
        if topic is None:
            raise TaxonomyNotFoundError(f"Topic '{topic_id}' not found.")

        prereq_topic = self.topic_repo.get_by_id(prerequisite_topic_id)
        if prereq_topic is None:
            raise TaxonomyNotFoundError(
                f"Prerequisite topic '{prerequisite_topic_id}' not found."
            )

        if self._is_postgres():
            self.db.execute(
                text(
                    "SELECT pg_advisory_xact_lock(hashtext('topic_prerequisites_dag'))"
                )
            )

        existing = self.topic_repo.get_prerequisite_link(
            topic_id, prerequisite_topic_id
        )
        if existing is not None:
            raise PrerequisiteValidationError(
                f"Prerequisite relationship from '{topic.identifier}' to '{prereq_topic.identifier}' already exists."
            )

        if self._would_create_cycle(topic_id, prerequisite_topic_id):
            raise PrerequisiteCycleError(
                f"Adding prerequisite '{prereq_topic.identifier}' to '{topic.identifier}' would create a cycle."
            )

        link = TopicPrerequisite(
            topic_id=topic_id,
            prerequisite_topic_id=prerequisite_topic_id,
            relationship_type=relationship_type,
        )
        self.db.add(link)
        try:
            if commit:
                self.db.commit()
                self.db.refresh(link)
            else:
                self.db.flush()
        except IntegrityError as exc:
            if commit:
                self.db.rollback()
            raise PrerequisiteValidationError(
                "Prerequisite relationship violates uniqueness or integrity constraints."
            ) from exc
        return link

    def remove_topic_prerequisite(
        self,
        topic_id: uuid.UUID,
        prerequisite_topic_id: uuid.UUID,
        *,
        commit: bool = True,
    ) -> None:
        link = self.topic_repo.get_prerequisite_link(topic_id, prerequisite_topic_id)
        if link is None:
            raise TaxonomyNotFoundError("Topic prerequisite relationship not found.")
        self.db.delete(link)
        if commit:
            self.db.commit()
        else:
            self.db.flush()

    # ------------------------------------------------------------------
    # Internal Helpers
    # ------------------------------------------------------------------

    def _is_postgres(self) -> bool:
        bind = self.db.get_bind()
        return bind is not None and bind.dialect.name == "postgresql"

    def _get_validated_topic(
        self, topic_id: uuid.UUID, *, include_inactive: bool
    ) -> Topic:
        topic = self.topic_repo.get_by_id(topic_id)
        if topic is None or (
            not include_inactive
            and (not topic.is_active or not topic.subject.is_active)
        ):
            raise TaxonomyNotFoundError(f"Topic '{topic_id}' not found.")
        return topic

    def _would_create_cycle(
        self, topic_id: uuid.UUID, prerequisite_topic_id: uuid.UUID
    ) -> bool:
        """
        Return True if `topic_id` is reachable from `prerequisite_topic_id`
        by traversing existing prerequisite edges.
        """
        edges = self.topic_repo.list_prerequisite_edges()
        adj: dict[uuid.UUID, list[uuid.UUID]] = {}
        for t_id, p_id in edges:
            adj.setdefault(t_id, []).append(p_id)

        visited: set[uuid.UUID] = set()
        queue: deque[uuid.UUID] = deque([prerequisite_topic_id])
        while queue:
            current = queue.popleft()
            if current == topic_id:
                return True
            if current in visited:
                continue
            visited.add(current)
            for nxt in adj.get(current, []):
                if nxt not in visited:
                    queue.append(nxt)
        return False

    def _get_topic_prerequisites_list(
        self, topic_id: uuid.UUID, *, include_inactive: bool
    ) -> list[TopicPrerequisiteResponse]:
        links = self.topic_repo.list_prerequisites(
            topic_id, include_inactive=include_inactive
        )
        return [
            TopicPrerequisiteResponse(
                prerequisite_topic_id=link.prerequisite_topic.id,
                identifier=link.prerequisite_topic.identifier,
                name=link.prerequisite_topic.name,
                subject_id=link.prerequisite_topic.subject_id,
                subject_identifier=link.prerequisite_topic.subject.identifier,
                relationship_type=link.relationship_type,
                is_active=link.prerequisite_topic.is_active,
            )
            for link in links
            if include_inactive or link.prerequisite_topic.subject.is_active
        ]

    @staticmethod
    def _extract_skill_mappings(topic: Topic) -> list[SkillMappingItem]:
        items = [
            SkillMappingItem(
                skill_id=ts.skill.id,
                canonical_name=ts.skill.canonical_name,
                category=ts.skill.category,
            )
            for ts in topic.topic_skills
        ]
        items.sort(key=lambda item: item.canonical_name.lower())
        return items

    @staticmethod
    def _to_subject_response(
        subject: Subject, *, include_inactive: bool
    ) -> SubjectResponse:
        disciplines = [
            DisciplineLinkSummary(
                discipline_id=ds.discipline.id,
                discipline_identifier=ds.discipline.identifier,
                discipline_name=ds.discipline.name,
                order_index=ds.order_index,
                is_core=ds.is_core,
            )
            for ds in subject.discipline_subjects
            if include_inactive or ds.discipline.is_active
        ]
        disciplines.sort(key=lambda d: (d.order_index, d.discipline_name.lower()))
        return SubjectResponse(
            id=subject.id,
            identifier=subject.identifier,
            name=subject.name,
            description=subject.description,
            is_active=subject.is_active,
            disciplines=disciplines,
            created_at=subject.created_at,
            updated_at=subject.updated_at,
        )

    @staticmethod
    def _to_topic_summary(topic: Topic) -> TopicSummaryResponse:
        return TopicSummaryResponse(
            id=topic.id,
            subject_id=topic.subject_id,
            subject_identifier=topic.subject.identifier,
            subject_name=topic.subject.name,
            identifier=topic.identifier,
            name=topic.name,
            description=topic.description,
            order_index=topic.order_index,
            is_active=topic.is_active,
            created_at=topic.created_at,
            updated_at=topic.updated_at,
        )
