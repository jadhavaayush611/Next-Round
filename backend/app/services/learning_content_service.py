import hashlib
import json
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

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
from app.models.taxonomy import LearningObjective, Topic
from app.models.user import User
from app.repositories.learning_content import (
    ExternalResourceRepository,
    StudyMaterialRepository,
)
from app.repositories.taxonomy import (
    EngineeringDisciplineRepository,
    SubjectRepository,
    TopicRepository,
)
from app.schemas.learning_content import (
    MAX_STUDY_MATERIAL_BODY_BYTES,
    ExternalResourceArchiveRequest,
    ExternalResourceAuthorResponse,
    ExternalResourceAvailabilityUpdate,
    ExternalResourceCreate,
    ExternalResourceResponse,
    ExternalResourceTopicLinkInput,
    ExternalResourceTopicSummary,
    ExternalResourceUpdate,
    StudyMaterialAuthorResponse,
    StudyMaterialCreate,
    StudyMaterialDetailResponse,
    StudyMaterialRevisionCreate,
    StudyMaterialSummaryResponse,
    StudyMaterialUpdate,
    TopicLearningCatalogResponse,
    validate_identifier_slug,
    validate_safe_text,
)
from app.utils.taxonomy_validation import validate_taxonomy_filters
from app.utils.url_validator import normalize_and_validate_url


class LearningContentError(Exception):
    """Base exception for learning content catalog operations."""


class ContentNotFoundError(LearningContentError):
    """Raised when a material, resource, or taxonomy filter target is missing."""


class ContentValidationError(LearningContentError):
    """Raised when content, URL, or topic/objective consistency rules fail."""


class ContentConflictError(LearningContentError):
    """Raised on immutability, lifecycle state, or uniqueness conflicts (409)."""


def compute_study_material_hash(
    *,
    identifier: str,
    material_type: StudyMaterialType,
    title: str,
    summary: str,
    body_markdown: str,
    difficulty: LearningDifficulty,
    estimated_minutes: int | None,
    content_metadata: dict[str, Any],
) -> str:
    """Compute canonical SHA-256 hash for a StudyMaterial version."""
    payload = {
        "identifier": identifier.strip().lower(),
        "material_type": material_type.value,
        "title": title.strip(),
        "summary": summary.strip(),
        "body_markdown": body_markdown,
        "difficulty": difficulty.value,
        "estimated_minutes": estimated_minutes,
        "content_metadata": content_metadata,
    }
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class LearningContentService:
    """
    Domain service managing the Hybrid Learning Content Catalog (Phase 6.3).
    Enforces immutability of published StudyMaterials, deterministic content hashing,
    URL normalization & deduplication, and active-taxonomy filtering.
    """

    def __init__(self, db: Session):
        self.db = db
        self.material_repo = StudyMaterialRepository(db)
        self.resource_repo = ExternalResourceRepository(db)
        self.discipline_repo = EngineeringDisciplineRepository(db)
        self.subject_repo = SubjectRepository(db)
        self.topic_repo = TopicRepository(db)

    def _is_postgres(self) -> bool:
        bind = self.db.get_bind()
        return bind is not None and bind.dialect.name == "postgresql"

    # ==========================================================================
    # Candidate-Facing Read Operations
    # ==========================================================================

    def list_published_materials(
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
    ) -> tuple[list[StudyMaterialSummaryResponse], int]:
        self._validate_taxonomy_filters(
            discipline_id=discipline_id,
            subject_id=subject_id,
            topic_id=topic_id,
            learning_objective_id=learning_objective_id,
            skill_id=skill_id,
        )
        items, total = self.material_repo.list_latest_published(
            discipline_id=discipline_id,
            subject_id=subject_id,
            topic_id=topic_id,
            learning_objective_id=learning_objective_id,
            skill_id=skill_id,
            material_type=material_type,
            difficulty=difficulty,
            search=search,
            limit=limit,
            offset=offset,
        )
        return [self._to_material_summary(m) for m in items], total

    def get_published_material(
        self,
        id_or_identifier: str | uuid.UUID,
        *,
        version: int | None = None,
    ) -> StudyMaterialDetailResponse:
        material: StudyMaterial | None = None
        target_uuid: uuid.UUID | None = None
        if isinstance(id_or_identifier, uuid.UUID):
            target_uuid = id_or_identifier
        else:
            try:
                target_uuid = uuid.UUID(id_or_identifier)
            except ValueError:
                target_uuid = None

        if target_uuid is not None:
            material = self.material_repo.get_by_id(target_uuid)
            if (
                material is not None
                and version is not None
                and material.version != version
            ):
                material = None
        else:
            ident = str(id_or_identifier).strip().lower()
            if version is not None:
                material = self.material_repo.get_by_identifier_and_version(
                    ident, version
                )
            else:
                material = self.material_repo.get_latest_published(ident)

        if material is None or material.status != ContentStatus.PUBLISHED:
            raise ContentNotFoundError(
                f"Published study material '{id_or_identifier}' not found."
            )

        if not material.topic.is_active or not material.topic.subject.is_active:
            raise ContentNotFoundError(
                f"Published study material '{id_or_identifier}' not found."
            )
        if (
            material.learning_objective is not None
            and not material.learning_objective.is_active
        ):
            raise ContentNotFoundError(
                f"Published study material '{id_or_identifier}' not found."
            )

        return self._to_material_detail(material)

    def list_published_external_resources(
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
    ) -> tuple[list[ExternalResourceResponse], int]:
        self._validate_taxonomy_filters(
            discipline_id=discipline_id,
            subject_id=subject_id,
            topic_id=topic_id,
            learning_objective_id=learning_objective_id,
            skill_id=skill_id,
        )
        items, total = self.resource_repo.list_published(
            discipline_id=discipline_id,
            subject_id=subject_id,
            topic_id=topic_id,
            learning_objective_id=learning_objective_id,
            skill_id=skill_id,
            resource_type=resource_type,
            access_type=access_type,
            difficulty=difficulty,
            availability_status=availability_status,
            search=search,
            limit=limit,
            offset=offset,
        )
        return [self._to_external_resource_response(r) for r in items], total

    def get_topic_catalog(
        self,
        topic_id: uuid.UUID,
        *,
        materials_limit: int = 20,
        materials_offset: int = 0,
        resources_limit: int = 20,
        resources_offset: int = 0,
    ) -> TopicLearningCatalogResponse:
        if materials_limit < 1 or materials_limit > 100:
            raise ContentValidationError("materials_limit must be between 1 and 100.")
        if materials_offset < 0:
            raise ContentValidationError("materials_offset must be non-negative.")
        if resources_limit < 1 or resources_limit > 100:
            raise ContentValidationError("resources_limit must be between 1 and 100.")
        if resources_offset < 0:
            raise ContentValidationError("resources_offset must be non-negative.")

        topic = self.topic_repo.get_by_id(topic_id)
        if topic is None or not topic.is_active or not topic.subject.is_active:
            raise ContentNotFoundError(f"Topic '{topic_id}' not found.")

        materials, total_materials = self.material_repo.list_latest_published(
            topic_id=topic.id,
            limit=materials_limit,
            offset=materials_offset,
        )
        resources, total_resources = self.resource_repo.list_published(
            topic_id=topic.id,
            limit=resources_limit,
            offset=resources_offset,
        )
        return TopicLearningCatalogResponse(
            topic_id=topic.id,
            topic_identifier=topic.identifier,
            topic_name=topic.name,
            subject_id=topic.subject.id,
            subject_identifier=topic.subject.identifier,
            subject_name=topic.subject.name,
            materials=[self._to_material_summary(m) for m in materials],
            external_resources=[
                self._to_external_resource_response(r) for r in resources
            ],
            total_materials=total_materials,
            total_resources=total_resources,
            materials_limit=materials_limit,
            materials_offset=materials_offset,
            resources_limit=resources_limit,
            resources_offset=resources_offset,
        )

    # ==========================================================================
    # Admin Authoring: StudyMaterial
    # ==========================================================================

    def create_draft_material(
        self, payload: StudyMaterialCreate, *, author: User
    ) -> StudyMaterialAuthorResponse:
        identifier = validate_identifier_slug(payload.identifier)
        validate_safe_text(
            payload.body_markdown,
            field_name="body_markdown",
            allow_newlines=True,
            max_utf8_bytes=MAX_STUDY_MATERIAL_BODY_BYTES,
        )
        self._validate_topic_and_objective(
            payload.topic_id, payload.learning_objective_id
        )

        if self._is_postgres():
            self.db.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
                {"lock_key": f"study_material:{identifier}"},
            )

        if self.material_repo.get_max_version(identifier) > 0:
            raise ContentConflictError(
                f"Study material identifier '{identifier}' already exists. Use revision creation instead."
            )

        content_hash = compute_study_material_hash(
            identifier=identifier,
            material_type=payload.material_type,
            title=payload.title,
            summary=payload.summary,
            body_markdown=payload.body_markdown,
            difficulty=payload.difficulty,
            estimated_minutes=payload.estimated_minutes,
            content_metadata=payload.content_metadata,
        )
        material = StudyMaterial(
            topic_id=payload.topic_id,
            learning_objective_id=payload.learning_objective_id,
            identifier=identifier,
            version=1,
            status=ContentStatus.DRAFT,
            material_type=payload.material_type,
            title=payload.title,
            summary=payload.summary,
            body_markdown=payload.body_markdown,
            difficulty=payload.difficulty,
            estimated_minutes=payload.estimated_minutes,
            order_index=payload.order_index,
            content_metadata=payload.content_metadata,
            content_hash=content_hash,
            created_by=author.id,
        )
        self.db.add(material)
        try:
            self.db.commit()
            self.db.refresh(material)
        except IntegrityError as exc:
            self.db.rollback()
            raise ContentConflictError(
                f"Study material '{identifier}' v1 conflicts with an existing record."
            ) from exc
        return StudyMaterialAuthorResponse.model_validate(material)

    def update_draft_material(
        self, material_id: uuid.UUID, payload: StudyMaterialUpdate
    ) -> StudyMaterialAuthorResponse:
        material = self.material_repo.get_by_id(material_id)
        if material is None:
            raise ContentNotFoundError(f"Study material '{material_id}' not found.")
        if material.status != ContentStatus.DRAFT:
            raise ContentConflictError(
                f"Study material '{material.identifier}' v{material.version} is {material.status.value} and cannot be modified. Create a new revision instead."
            )

        new_topic_id = (
            payload.topic_id if payload.topic_id is not None else material.topic_id
        )
        if payload.clear_learning_objective:
            new_lo_id = None
        elif payload.learning_objective_id is not None:
            new_lo_id = payload.learning_objective_id
        else:
            new_lo_id = material.learning_objective_id

        self._validate_topic_and_objective(new_topic_id, new_lo_id)

        material.topic_id = new_topic_id
        material.learning_objective_id = new_lo_id
        if payload.material_type is not None:
            material.material_type = payload.material_type
        if payload.title is not None:
            material.title = payload.title
        if payload.summary is not None:
            material.summary = payload.summary
        if payload.body_markdown is not None:
            validate_safe_text(
                payload.body_markdown,
                field_name="body_markdown",
                allow_newlines=True,
                max_utf8_bytes=MAX_STUDY_MATERIAL_BODY_BYTES,
            )
            material.body_markdown = payload.body_markdown
        if payload.difficulty is not None:
            material.difficulty = payload.difficulty
        if payload.estimated_minutes is not None:
            material.estimated_minutes = payload.estimated_minutes
        if payload.order_index is not None:
            material.order_index = payload.order_index
        if payload.content_metadata is not None:
            material.content_metadata = payload.content_metadata

        material.content_hash = compute_study_material_hash(
            identifier=material.identifier,
            material_type=material.material_type,
            title=material.title,
            summary=material.summary,
            body_markdown=material.body_markdown,
            difficulty=material.difficulty,
            estimated_minutes=material.estimated_minutes,
            content_metadata=material.content_metadata,
        )
        self.db.commit()
        self.db.refresh(material)
        return StudyMaterialAuthorResponse.model_validate(material)

    def create_material_revision(
        self,
        identifier: str,
        payload: StudyMaterialRevisionCreate,
        *,
        author: User,
    ) -> StudyMaterialAuthorResponse:
        cleaned_ident = validate_identifier_slug(identifier)

        if self._is_postgres():
            self.db.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
                {"lock_key": f"study_material:{cleaned_ident}"},
            )

        max_version = self.material_repo.get_max_version(cleaned_ident)
        if max_version == 0:
            raise ContentNotFoundError(
                f"Study material identifier '{cleaned_ident}' not found."
            )

        base = self.material_repo.get_by_identifier_and_version(
            cleaned_ident, max_version
        )
        assert base is not None

        new_topic_id = (
            payload.topic_id if payload.topic_id is not None else base.topic_id
        )
        if payload.clear_learning_objective:
            new_lo_id = None
        elif payload.learning_objective_id is not None:
            new_lo_id = payload.learning_objective_id
        else:
            new_lo_id = base.learning_objective_id

        self._validate_topic_and_objective(new_topic_id, new_lo_id)

        new_body = (
            payload.body_markdown
            if payload.body_markdown is not None
            else base.body_markdown
        )
        validate_safe_text(
            new_body,
            field_name="body_markdown",
            allow_newlines=True,
            max_utf8_bytes=MAX_STUDY_MATERIAL_BODY_BYTES,
        )

        new_type = (
            payload.material_type
            if payload.material_type is not None
            else base.material_type
        )
        new_title = payload.title if payload.title is not None else base.title
        new_summary = payload.summary if payload.summary is not None else base.summary
        new_diff = (
            payload.difficulty if payload.difficulty is not None else base.difficulty
        )
        new_est = (
            payload.estimated_minutes
            if payload.estimated_minutes is not None
            else base.estimated_minutes
        )
        new_order = (
            payload.order_index if payload.order_index is not None else base.order_index
        )
        new_meta = (
            dict(payload.content_metadata)
            if payload.content_metadata is not None
            else dict(base.content_metadata)
        )

        content_hash = compute_study_material_hash(
            identifier=cleaned_ident,
            material_type=new_type,
            title=new_title,
            summary=new_summary,
            body_markdown=new_body,
            difficulty=new_diff,
            estimated_minutes=new_est,
            content_metadata=new_meta,
        )

        revision = StudyMaterial(
            topic_id=new_topic_id,
            learning_objective_id=new_lo_id,
            identifier=cleaned_ident,
            version=max_version + 1,
            status=ContentStatus.DRAFT,
            material_type=new_type,
            title=new_title,
            summary=new_summary,
            body_markdown=new_body,
            difficulty=new_diff,
            estimated_minutes=new_est,
            order_index=new_order,
            content_metadata=new_meta,
            content_hash=content_hash,
            created_by=author.id,
        )
        self.db.add(revision)
        try:
            self.db.commit()
            self.db.refresh(revision)
        except IntegrityError as exc:
            self.db.rollback()
            raise ContentConflictError(
                f"Concurrent revision conflict for study material '{cleaned_ident}'."
            ) from exc
        return StudyMaterialAuthorResponse.model_validate(revision)

    def publish_material(self, material_id: uuid.UUID) -> StudyMaterialAuthorResponse:
        material = self.material_repo.get_by_id(material_id)
        if material is None:
            raise ContentNotFoundError(f"Study material '{material_id}' not found.")
        if material.status != ContentStatus.DRAFT:
            raise ContentConflictError(
                f"Only DRAFT study materials can be published (current status: {material.status.value})."
            )

        self._validate_active_taxonomy_for_publish(
            material.topic_id, material.learning_objective_id
        )

        material.status = ContentStatus.PUBLISHED
        material.published_at = datetime.now(UTC)
        material.content_hash = compute_study_material_hash(
            identifier=material.identifier,
            material_type=material.material_type,
            title=material.title,
            summary=material.summary,
            body_markdown=material.body_markdown,
            difficulty=material.difficulty,
            estimated_minutes=material.estimated_minutes,
            content_metadata=material.content_metadata,
        )
        self.db.commit()
        self.db.refresh(material)
        return StudyMaterialAuthorResponse.model_validate(material)

    def archive_material(self, material_id: uuid.UUID) -> StudyMaterialAuthorResponse:
        material = self.material_repo.get_by_id(material_id)
        if material is None:
            raise ContentNotFoundError(f"Study material '{material_id}' not found.")
        if material.status == ContentStatus.ARCHIVED:
            raise ContentConflictError("Study material is already ARCHIVED.")

        material.status = ContentStatus.ARCHIVED
        material.archived_at = datetime.now(UTC)
        self.db.commit()
        self.db.refresh(material)
        return StudyMaterialAuthorResponse.model_validate(material)

    # ==========================================================================
    # Admin Authoring: ExternalResource
    # ==========================================================================

    def create_external_resource(
        self, payload: ExternalResourceCreate, *, author: User
    ) -> ExternalResourceAuthorResponse:
        try:
            normalized_url = normalize_and_validate_url(payload.url, source_type=None)
        except ValueError as exc:
            raise ContentValidationError(str(exc)) from exc

        existing = self.resource_repo.get_by_normalized_url(normalized_url)
        if existing is not None:
            raise ContentConflictError(
                f"External resource with normalized URL '{normalized_url}' already exists."
            )

        self._validate_topic_links(payload.topics)

        resource = ExternalResource(
            url=payload.url.strip(),
            normalized_url=normalized_url,
            title=payload.title,
            description=payload.description,
            provider=payload.provider,
            resource_type=payload.resource_type,
            difficulty=payload.difficulty,
            access_type=payload.access_type,
            status=ContentStatus.DRAFT,
            availability_status=payload.availability_status,
            created_by=author.id,
        )
        self.db.add(resource)
        try:
            self.db.flush()

            for link in payload.topics:
                self.db.add(
                    ExternalResourceTopic(
                        external_resource_id=resource.id,
                        topic_id=link.topic_id,
                        learning_objective_id=link.learning_objective_id,
                        order_index=link.order_index,
                    )
                )

            self.db.commit()
        except IntegrityError as exc:
            self.db.rollback()
            raise ContentConflictError(
                "External resource conflicts with an existing normalized URL or duplicate topic association."
            ) from exc

        refreshed = self.resource_repo.get_by_id(resource.id)
        assert refreshed is not None
        return self._to_external_resource_author_response(refreshed)

    def update_external_resource(
        self, resource_id: uuid.UUID, payload: ExternalResourceUpdate
    ) -> ExternalResourceAuthorResponse:
        resource = self.resource_repo.get_by_id(resource_id)
        if resource is None:
            raise ContentNotFoundError(f"External resource '{resource_id}' not found.")
        if resource.status == ContentStatus.ARCHIVED:
            raise ContentConflictError(
                "Archived external resources cannot be modified."
            )

        if payload.url is not None:
            try:
                normalized_url = normalize_and_validate_url(
                    payload.url, source_type=None
                )
            except ValueError as exc:
                raise ContentValidationError(str(exc)) from exc
            existing = self.resource_repo.get_by_normalized_url(normalized_url)
            if existing is not None and existing.id != resource.id:
                raise ContentConflictError(
                    f"External resource with normalized URL '{normalized_url}' already exists."
                )
            resource.url = payload.url.strip()
            resource.normalized_url = normalized_url

        if payload.title is not None:
            resource.title = payload.title
        if payload.description is not None:
            resource.description = payload.description
        if payload.provider is not None:
            resource.provider = payload.provider
        if payload.resource_type is not None:
            resource.resource_type = payload.resource_type
        if payload.difficulty is not None:
            resource.difficulty = payload.difficulty
        if payload.access_type is not None:
            resource.access_type = payload.access_type

        if payload.topics is not None:
            self._validate_topic_links(payload.topics)
            if resource.status == ContentStatus.PUBLISHED and not payload.topics:
                raise ContentConflictError(
                    "Published external resource must remain associated with at least one topic."
                )
            if resource.status == ContentStatus.PUBLISHED:
                for link in payload.topics:
                    self._validate_active_taxonomy_for_publish(
                        link.topic_id, link.learning_objective_id
                    )
            resource.topic_links.clear()
            self.db.flush()
            for link in payload.topics:
                resource.topic_links.append(
                    ExternalResourceTopic(
                        external_resource_id=resource.id,
                        topic_id=link.topic_id,
                        learning_objective_id=link.learning_objective_id,
                        order_index=link.order_index,
                    )
                )

        try:
            self.db.commit()
        except IntegrityError as exc:
            self.db.rollback()
            raise ContentConflictError(
                "External resource update conflicts with normalized URL or duplicate topic association."
            ) from exc

        refreshed = self.resource_repo.get_by_id(resource.id)
        assert refreshed is not None
        return self._to_external_resource_author_response(refreshed)

    def update_external_resource_availability(
        self,
        resource_id: uuid.UUID,
        payload: ExternalResourceAvailabilityUpdate,
    ) -> ExternalResourceAuthorResponse:
        resource = self.resource_repo.get_by_id(resource_id)
        if resource is None:
            raise ContentNotFoundError(f"External resource '{resource_id}' not found.")
        if resource.status == ContentStatus.ARCHIVED:
            raise ContentConflictError(
                "Cannot update availability on an ARCHIVED external resource."
            )

        resource.availability_status = payload.availability_status
        resource.last_checked_at = payload.last_checked_at or datetime.now(UTC)
        self.db.commit()
        refreshed = self.resource_repo.get_by_id(resource.id)
        assert refreshed is not None
        return self._to_external_resource_author_response(refreshed)

    def publish_external_resource(
        self, resource_id: uuid.UUID
    ) -> ExternalResourceAuthorResponse:
        resource = self.resource_repo.get_by_id(resource_id)
        if resource is None:
            raise ContentNotFoundError(f"External resource '{resource_id}' not found.")
        if resource.status != ContentStatus.DRAFT:
            raise ContentConflictError(
                f"Only DRAFT external resources can be published (current status: {resource.status.value})."
            )
        if not resource.topic_links:
            raise ContentConflictError(
                "External resource must be associated with at least one topic before publishing."
            )

        for link in resource.topic_links:
            self._validate_active_taxonomy_for_publish(
                link.topic_id, link.learning_objective_id
            )

        resource.status = ContentStatus.PUBLISHED
        self.db.commit()
        refreshed = self.resource_repo.get_by_id(resource.id)
        assert refreshed is not None
        return self._to_external_resource_author_response(refreshed)

    def archive_external_resource(
        self,
        resource_id: uuid.UUID,
        payload: ExternalResourceArchiveRequest | None = None,
    ) -> ExternalResourceAuthorResponse:
        resource = self.resource_repo.get_by_id(resource_id)
        if resource is None:
            raise ContentNotFoundError(f"External resource '{resource_id}' not found.")
        if resource.status == ContentStatus.ARCHIVED:
            raise ContentConflictError("External resource is already ARCHIVED.")

        resource.status = ContentStatus.ARCHIVED
        resource.archived_at = datetime.now(UTC)
        if payload is not None and payload.archived_reason is not None:
            resource.archived_reason = payload.archived_reason
        self.db.commit()
        refreshed = self.resource_repo.get_by_id(resource.id)
        assert refreshed is not None
        return self._to_external_resource_author_response(refreshed)

    # ==========================================================================
    # Internal Validation & Mapping Helpers
    # ==========================================================================

    def _validate_taxonomy_filters(
        self,
        *,
        discipline_id: uuid.UUID | None,
        subject_id: uuid.UUID | None,
        topic_id: uuid.UUID | None,
        learning_objective_id: uuid.UUID | None,
        skill_id: uuid.UUID | None = None,
    ) -> None:
        validate_taxonomy_filters(
            self.db,
            discipline_id=discipline_id,
            subject_id=subject_id,
            topic_id=topic_id,
            learning_objective_id=learning_objective_id,
            skill_id=skill_id,
            include_inactive=False,
            not_found_exc=ContentNotFoundError,
            validation_exc=ContentValidationError,
        )

    def _validate_topic_and_objective(
        self, topic_id: uuid.UUID, learning_objective_id: uuid.UUID | None
    ) -> tuple[Topic, LearningObjective | None]:
        topic = self.topic_repo.get_by_id(topic_id)
        if topic is None:
            raise ContentNotFoundError(f"Topic '{topic_id}' not found.")

        lo: LearningObjective | None = None
        if learning_objective_id is not None:
            lo = self.db.execute(
                select(LearningObjective).where(
                    LearningObjective.id == learning_objective_id
                )
            ).scalar_one_or_none()
            if lo is None:
                raise ContentNotFoundError(
                    f"Learning objective '{learning_objective_id}' not found."
                )
            if lo.topic_id != topic.id:
                raise ContentValidationError(
                    f"Learning objective '{lo.identifier}' belongs to topic '{lo.topic_id}', not '{topic.id}'."
                )
        return topic, lo

    def _validate_active_taxonomy_for_publish(
        self, topic_id: uuid.UUID, learning_objective_id: uuid.UUID | None
    ) -> None:
        topic, lo = self._validate_topic_and_objective(topic_id, learning_objective_id)
        if not topic.is_active or not topic.subject.is_active:
            raise ContentConflictError(
                f"Cannot publish content under inactive topic '{topic.identifier}' or inactive subject."
            )
        if lo is not None and not lo.is_active:
            raise ContentConflictError(
                f"Cannot publish content under inactive learning objective '{lo.identifier}'."
            )

    def _validate_topic_links(
        self, links: list[ExternalResourceTopicLinkInput]
    ) -> None:
        seen_null_lo: set[uuid.UUID] = set()
        seen_with_lo: set[tuple[uuid.UUID, uuid.UUID]] = set()
        for link in links:
            self._validate_topic_and_objective(
                link.topic_id, link.learning_objective_id
            )
            if link.learning_objective_id is None:
                if link.topic_id in seen_null_lo:
                    raise ContentValidationError(
                        f"Duplicate topic-level association for topic '{link.topic_id}'."
                    )
                seen_null_lo.add(link.topic_id)
            else:
                key = (link.topic_id, link.learning_objective_id)
                if key in seen_with_lo:
                    raise ContentValidationError(
                        f"Duplicate objective-level association for topic '{link.topic_id}' and objective '{link.learning_objective_id}'."
                    )
                seen_with_lo.add(key)

    @staticmethod
    def _to_material_summary(material: StudyMaterial) -> StudyMaterialSummaryResponse:
        return StudyMaterialSummaryResponse(
            id=material.id,
            topic_id=material.topic_id,
            topic_identifier=material.topic.identifier,
            topic_name=material.topic.name,
            learning_objective_id=material.learning_objective_id,
            identifier=material.identifier,
            version=material.version,
            material_type=material.material_type,
            title=material.title,
            summary=material.summary,
            difficulty=material.difficulty,
            estimated_minutes=material.estimated_minutes,
            order_index=material.order_index,
            published_at=material.published_at,
        )

    @staticmethod
    def _to_material_detail(material: StudyMaterial) -> StudyMaterialDetailResponse:
        return StudyMaterialDetailResponse(
            id=material.id,
            topic_id=material.topic_id,
            topic_identifier=material.topic.identifier,
            topic_name=material.topic.name,
            learning_objective_id=material.learning_objective_id,
            identifier=material.identifier,
            version=material.version,
            material_type=material.material_type,
            title=material.title,
            summary=material.summary,
            body_markdown=material.body_markdown,
            difficulty=material.difficulty,
            estimated_minutes=material.estimated_minutes,
            order_index=material.order_index,
            content_metadata=material.content_metadata,
            content_hash=material.content_hash,
            published_at=material.published_at,
        )

    @staticmethod
    def _extract_active_topic_summaries(
        resource: ExternalResource,
    ) -> list[ExternalResourceTopicSummary]:
        summaries = [
            ExternalResourceTopicSummary(
                topic_id=link.topic.id,
                topic_identifier=link.topic.identifier,
                topic_name=link.topic.name,
                learning_objective_id=link.learning_objective_id,
                order_index=link.order_index,
            )
            for link in resource.topic_links
            if link.topic.is_active
            and link.topic.subject.is_active
            and (link.learning_objective is None or link.learning_objective.is_active)
        ]
        summaries.sort(key=lambda s: (s.order_index, s.topic_identifier))
        return summaries

    @classmethod
    def _to_external_resource_response(
        cls, resource: ExternalResource
    ) -> ExternalResourceResponse:
        return ExternalResourceResponse(
            id=resource.id,
            url=resource.url,
            normalized_url=resource.normalized_url,
            title=resource.title,
            description=resource.description,
            provider=resource.provider,
            resource_type=resource.resource_type,
            difficulty=resource.difficulty,
            access_type=resource.access_type,
            availability_status=resource.availability_status,
            last_checked_at=resource.last_checked_at,
            topics=cls._extract_active_topic_summaries(resource),
        )

    @staticmethod
    def _to_external_resource_author_response(
        resource: ExternalResource,
    ) -> ExternalResourceAuthorResponse:
        topics = [
            ExternalResourceTopicSummary(
                topic_id=link.topic.id,
                topic_identifier=link.topic.identifier,
                topic_name=link.topic.name,
                learning_objective_id=link.learning_objective_id,
                order_index=link.order_index,
            )
            for link in resource.topic_links
        ]
        topics.sort(key=lambda s: (s.order_index, s.topic_identifier))
        return ExternalResourceAuthorResponse(
            id=resource.id,
            url=resource.url,
            normalized_url=resource.normalized_url,
            title=resource.title,
            description=resource.description,
            provider=resource.provider,
            resource_type=resource.resource_type,
            difficulty=resource.difficulty,
            access_type=resource.access_type,
            status=resource.status,
            availability_status=resource.availability_status,
            last_checked_at=resource.last_checked_at,
            archived_reason=resource.archived_reason,
            archived_at=resource.archived_at,
            created_by=resource.created_by,
            created_at=resource.created_at,
            updated_at=resource.updated_at,
            topics=topics,
        )
