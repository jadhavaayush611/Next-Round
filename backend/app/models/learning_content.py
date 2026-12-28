import enum
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import JSON

from app.db.session import Base

if TYPE_CHECKING:
    from app.models.taxonomy import LearningObjective, Topic
    from app.models.user import User


class ContentStatus(enum.StrEnum):
    """Editorial lifecycle status for learning materials and external resources."""

    DRAFT = "DRAFT"
    PUBLISHED = "PUBLISHED"
    ARCHIVED = "ARCHIVED"


class LearningDifficulty(enum.StrEnum):
    """Dedicated difficulty classification for learning content."""

    BEGINNER = "BEGINNER"
    INTERMEDIATE = "INTERMEDIATE"
    ADVANCED = "ADVANCED"
    EXPERT = "EXPERT"


class StudyMaterialType(enum.StrEnum):
    """Classification of internal learning material."""

    EXPLANATION = "EXPLANATION"
    REVISION_NOTE = "REVISION_NOTE"
    WORKED_EXAMPLE = "WORKED_EXAMPLE"
    FORMULA_SHEET = "FORMULA_SHEET"


class ExternalResourceType(enum.StrEnum):
    """Classification of external learning references."""

    DOCUMENTATION = "DOCUMENTATION"
    COURSE = "COURSE"
    TUTORIAL = "TUTORIAL"
    VIDEO = "VIDEO"
    TEXTBOOK = "TEXTBOOK"
    PAPER = "PAPER"


class ExternalAccessType(enum.StrEnum):
    """Access model for external learning resources."""

    FREE = "FREE"
    FREEMIUM = "FREEMIUM"
    PAID = "PAID"
    INSTITUTIONAL = "INSTITUTIONAL"


class ResourceAvailabilityStatus(enum.StrEnum):
    """Link availability status for external learning resources."""

    UNVERIFIED = "UNVERIFIED"
    AVAILABLE = "AVAILABLE"
    UNAVAILABLE = "UNAVAILABLE"


class StudyMaterial(Base):
    """
    Internally authored, versioned learning material (explanations, revision notes,
    worked examples, formula sheets) linked to the engineering taxonomy.

    Invariants:
    - Unique (identifier, version) with positive version >= 1.
    - PUBLISHED and ARCHIVED versions are strictly immutable.
    - Optional learning_objective_id must belong to the same topic_id (enforced in service).
    - Deterministic SHA-256 content_hash covers canonicalized content and metadata.
    """

    __tablename__ = "study_materials"
    __table_args__ = (
        UniqueConstraint(
            "identifier",
            "version",
            name="uq_study_materials_identifier_version",
        ),
        CheckConstraint(
            "length(trim(identifier)) > 0",
            name="ck_study_materials_identifier_not_empty",
        ),
        CheckConstraint(
            "identifier = lower(trim(identifier))",
            name="ck_study_materials_identifier_lowercase",
        ),
        CheckConstraint(
            "version >= 1",
            name="ck_study_materials_version_positive",
        ),
        CheckConstraint(
            "length(trim(title)) > 0",
            name="ck_study_materials_title_not_empty",
        ),
        CheckConstraint(
            "length(trim(summary)) > 0",
            name="ck_study_materials_summary_not_empty",
        ),
        CheckConstraint(
            "length(trim(body_markdown)) > 0",
            name="ck_study_materials_body_not_empty",
        ),
        CheckConstraint(
            "estimated_minutes IS NULL OR estimated_minutes > 0",
            name="ck_study_materials_estimated_minutes_positive",
        ),
        CheckConstraint(
            "order_index >= 0",
            name="ck_study_materials_order_non_negative",
        ),
        CheckConstraint(
            "length(content_hash) = 64",
            name="ck_study_materials_content_hash_len",
        ),
        Index("ix_study_materials_identifier", "identifier"),
        Index(
            "ix_study_materials_topic_status_order",
            "topic_id",
            "status",
            "order_index",
        ),
        Index("ix_study_materials_lo_status", "learning_objective_id", "status"),
        Index("ix_study_materials_status", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    topic_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("topics.id", ondelete="RESTRICT"),
        nullable=False,
    )
    learning_objective_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("learning_objectives.id", ondelete="RESTRICT"),
        nullable=True,
    )
    identifier: Mapped[str] = mapped_column(String(100), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[ContentStatus] = mapped_column(
        Enum(
            ContentStatus,
            name="content_status",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
        default=ContentStatus.DRAFT,
    )
    material_type: Mapped[StudyMaterialType] = mapped_column(
        Enum(
            StudyMaterialType,
            name="study_material_type",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    body_markdown: Mapped[str] = mapped_column(Text, nullable=False)
    difficulty: Mapped[LearningDifficulty] = mapped_column(
        Enum(
            LearningDifficulty,
            name="learning_difficulty",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
    )
    estimated_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    order_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    content_metadata: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(postgresql.JSONB, "postgresql"),
        default=dict,
        nullable=False,
    )
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    published_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    archived_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    # Relationships
    topic: Mapped["Topic"] = relationship("Topic")
    learning_objective: Mapped["LearningObjective | None"] = relationship(
        "LearningObjective"
    )
    author: Mapped["User | None"] = relationship("User")


class ExternalResource(Base):
    """
    Curated external learning reference (documentation, courses, tutorials, videos, etc.).
    Globally deduplicated by normalized_url and reusable across multiple topics/objectives.
    """

    __tablename__ = "external_resources"
    __table_args__ = (
        CheckConstraint(
            "length(trim(url)) > 0",
            name="ck_external_resources_url_not_empty",
        ),
        CheckConstraint(
            "length(trim(normalized_url)) > 0",
            name="ck_external_resources_normalized_url_not_empty",
        ),
        CheckConstraint(
            "length(trim(title)) > 0",
            name="ck_external_resources_title_not_empty",
        ),
        CheckConstraint(
            "length(trim(description)) > 0",
            name="ck_external_resources_description_not_empty",
        ),
        CheckConstraint(
            "length(trim(provider)) > 0",
            name="ck_external_resources_provider_not_empty",
        ),
        Index("ix_external_resources_status", "status"),
        Index("ix_external_resources_availability", "availability_status"),
        Index("ix_external_resources_type_diff", "resource_type", "difficulty"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    url: Mapped[str] = mapped_column(String(2048), nullable=False)
    normalized_url: Mapped[str] = mapped_column(
        String(2048), unique=True, nullable=False
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str] = mapped_column(String(100), nullable=False)
    resource_type: Mapped[ExternalResourceType] = mapped_column(
        Enum(
            ExternalResourceType,
            name="external_resource_type",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
    )
    difficulty: Mapped[LearningDifficulty] = mapped_column(
        Enum(
            LearningDifficulty,
            name="learning_difficulty",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
    )
    access_type: Mapped[ExternalAccessType] = mapped_column(
        Enum(
            ExternalAccessType,
            name="external_access_type",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
        default=ExternalAccessType.FREE,
    )
    status: Mapped[ContentStatus] = mapped_column(
        Enum(
            ContentStatus,
            name="content_status",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
        default=ContentStatus.DRAFT,
    )
    availability_status: Mapped[ResourceAvailabilityStatus] = mapped_column(
        Enum(
            ResourceAvailabilityStatus,
            name="resource_availability_status",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
        default=ResourceAvailabilityStatus.UNVERIFIED,
    )
    last_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    archived_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    archived_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    # Relationships
    topic_links: Mapped[list["ExternalResourceTopic"]] = relationship(
        "ExternalResourceTopic",
        back_populates="external_resource",
        cascade="all, delete-orphan",
        order_by="ExternalResourceTopic.order_index.asc()",
    )
    author: Mapped["User | None"] = relationship("User")


class ExternalResourceTopic(Base):
    """
    Associates an ExternalResource with a Topic and optional LearningObjective.
    Uses dual partial unique indexes to prevent duplicate topic-level links
    (learning_objective_id IS NULL) while permitting multiple objective-level links
    for the same resource and topic.
    """

    __tablename__ = "external_resource_topics"
    __table_args__ = (
        CheckConstraint(
            "order_index >= 0",
            name="ck_external_resource_topics_order_non_negative",
        ),
        Index(
            "uq_ext_res_topics_res_topic_null_lo",
            "external_resource_id",
            "topic_id",
            unique=True,
            postgresql_where=text("learning_objective_id IS NULL"),
            sqlite_where=text("learning_objective_id IS NULL"),
        ),
        Index(
            "uq_ext_res_topics_res_topic_lo",
            "external_resource_id",
            "topic_id",
            "learning_objective_id",
            unique=True,
            postgresql_where=text("learning_objective_id IS NOT NULL"),
            sqlite_where=text("learning_objective_id IS NOT NULL"),
        ),
        Index("ix_external_resource_topics_resource_id", "external_resource_id"),
        Index(
            "ix_external_resource_topics_topic_order",
            "topic_id",
            "order_index",
        ),
        Index("ix_external_resource_topics_lo_id", "learning_objective_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    external_resource_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("external_resources.id", ondelete="CASCADE"),
        nullable=False,
    )
    topic_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("topics.id", ondelete="RESTRICT"),
        nullable=False,
    )
    learning_objective_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("learning_objectives.id", ondelete="RESTRICT"),
        nullable=True,
    )
    order_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )

    # Relationships
    external_resource: Mapped["ExternalResource"] = relationship(
        "ExternalResource", back_populates="topic_links"
    )
    topic: Mapped["Topic"] = relationship("Topic")
    learning_objective: Mapped["LearningObjective | None"] = relationship(
        "LearningObjective"
    )
