import enum
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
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
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.session import Base

if TYPE_CHECKING:
    from app.models.competency import Competency
    from app.models.skill import Skill


class PrerequisiteType(enum.StrEnum):
    """Relationship strength between a topic and its prerequisite topic."""

    REQUIRED = "REQUIRED"
    RECOMMENDED = "RECOMMENDED"


class EngineeringDiscipline(Base):
    """
    Top-level engineering discipline in the placement preparation taxonomy
    (e.g., computer-science, electronics, electrical, mechanical, civil).
    """

    __tablename__ = "engineering_disciplines"
    __table_args__ = (
        CheckConstraint(
            "length(trim(identifier)) > 0",
            name="ck_engineering_disciplines_identifier_not_empty",
        ),
        CheckConstraint(
            "identifier = lower(trim(identifier))",
            name="ck_engineering_disciplines_identifier_lowercase",
        ),
        CheckConstraint(
            "length(trim(name)) > 0",
            name="ck_engineering_disciplines_name_not_empty",
        ),
        CheckConstraint(
            "length(trim(description)) > 0",
            name="ck_engineering_disciplines_description_not_empty",
        ),
        Index(
            "uq_engineering_disciplines_identifier_lower",
            text("lower(trim(identifier))"),
            unique=True,
        ),
        Index("ix_engineering_disciplines_is_active", "is_active"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    identifier: Mapped[str] = mapped_column(
        String(100), unique=True, nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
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
    discipline_subjects: Mapped[list["DisciplineSubject"]] = relationship(
        "DisciplineSubject",
        back_populates="discipline",
        order_by="DisciplineSubject.order_index.asc()",
    )


class Subject(Base):
    """
    Engineering subject that may belong to one or more EngineeringDisciplines
    (e.g., engineering-mathematics, digital-logic, data-structures-algorithms).
    """

    __tablename__ = "subjects"
    __table_args__ = (
        CheckConstraint(
            "length(trim(identifier)) > 0",
            name="ck_subjects_identifier_not_empty",
        ),
        CheckConstraint(
            "identifier = lower(trim(identifier))",
            name="ck_subjects_identifier_lowercase",
        ),
        CheckConstraint(
            "length(trim(name)) > 0",
            name="ck_subjects_name_not_empty",
        ),
        CheckConstraint(
            "length(trim(description)) > 0",
            name="ck_subjects_description_not_empty",
        ),
        Index(
            "uq_subjects_identifier_lower",
            text("lower(trim(identifier))"),
            unique=True,
        ),
        Index("ix_subjects_is_active", "is_active"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    identifier: Mapped[str] = mapped_column(
        String(100), unique=True, nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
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
    discipline_subjects: Mapped[list["DisciplineSubject"]] = relationship(
        "DisciplineSubject",
        back_populates="subject",
    )
    topics: Mapped[list["Topic"]] = relationship(
        "Topic",
        back_populates="subject",
        order_by="Topic.order_index.asc()",
    )


class DisciplineSubject(Base):
    """
    Many-to-many association linking EngineeringDisciplines and Subjects
    with discipline-specific ordering and core-curriculum metadata.
    """

    __tablename__ = "discipline_subjects"
    __table_args__ = (
        UniqueConstraint(
            "discipline_id",
            "subject_id",
            name="uq_discipline_subjects_discipline_subject",
        ),
        CheckConstraint(
            "order_index >= 0",
            name="ck_discipline_subjects_order_non_negative",
        ),
        Index(
            "ix_discipline_subjects_discipline_order",
            "discipline_id",
            "order_index",
        ),
        Index("ix_discipline_subjects_subject_id", "subject_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    discipline_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("engineering_disciplines.id", ondelete="RESTRICT"),
        nullable=False,
    )
    subject_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("subjects.id", ondelete="RESTRICT"),
        nullable=False,
    )
    order_index: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    is_core: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )

    # Relationships
    discipline: Mapped["EngineeringDiscipline"] = relationship(
        "EngineeringDiscipline", back_populates="discipline_subjects"
    )
    subject: Mapped["Subject"] = relationship(
        "Subject", back_populates="discipline_subjects"
    )


class Topic(Base):
    """
    Curriculum topic belonging to a specific Subject.
    Preserves historical stability via is_active soft-deprecation and RESTRICT FKs.
    """

    __tablename__ = "topics"
    __table_args__ = (
        UniqueConstraint(
            "subject_id",
            "identifier",
            name="uq_topics_subject_identifier",
        ),
        Index(
            "uq_topics_subject_identifier_lower",
            "subject_id",
            text("lower(trim(identifier))"),
            unique=True,
        ),
        CheckConstraint(
            "length(trim(identifier)) > 0",
            name="ck_topics_identifier_not_empty",
        ),
        CheckConstraint(
            "identifier = lower(trim(identifier))",
            name="ck_topics_identifier_lowercase",
        ),
        CheckConstraint(
            "length(trim(name)) > 0",
            name="ck_topics_name_not_empty",
        ),
        CheckConstraint(
            "length(trim(description)) > 0",
            name="ck_topics_description_not_empty",
        ),
        CheckConstraint(
            "order_index >= 0",
            name="ck_topics_order_non_negative",
        ),
        Index("ix_topics_subject_order", "subject_id", "order_index"),
        Index("ix_topics_is_active", "is_active"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    subject_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("subjects.id", ondelete="RESTRICT"),
        nullable=False,
    )
    identifier: Mapped[str] = mapped_column(String(100), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    order_index: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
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
    subject: Mapped["Subject"] = relationship("Subject", back_populates="topics")
    prerequisite_links: Mapped[list["TopicPrerequisite"]] = relationship(
        "TopicPrerequisite",
        foreign_keys="TopicPrerequisite.topic_id",
        back_populates="topic",
    )
    dependent_links: Mapped[list["TopicPrerequisite"]] = relationship(
        "TopicPrerequisite",
        foreign_keys="TopicPrerequisite.prerequisite_topic_id",
        back_populates="prerequisite_topic",
    )
    topic_skills: Mapped[list["TopicSkill"]] = relationship(
        "TopicSkill",
        back_populates="topic",
        cascade="all, delete-orphan",
    )
    learning_objectives: Mapped[list["LearningObjective"]] = relationship(
        "LearningObjective",
        back_populates="topic",
        order_by="LearningObjective.identifier.asc()",
    )


class TopicPrerequisite(Base):
    """
    Directed prerequisite relationship between two Topics.
    Database constraints prevent self-references and duplicates; service layer enforces acyclicity.
    ON DELETE RESTRICT preserves historical curriculum references.
    """

    __tablename__ = "topic_prerequisites"
    __table_args__ = (
        UniqueConstraint(
            "topic_id",
            "prerequisite_topic_id",
            name="uq_topic_prerequisites_topic_prereq",
        ),
        CheckConstraint(
            "topic_id != prerequisite_topic_id",
            name="ck_topic_prerequisites_no_self_reference",
        ),
        Index("ix_topic_prerequisites_topic_id", "topic_id"),
        Index("ix_topic_prerequisites_prereq_id", "prerequisite_topic_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    topic_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("topics.id", ondelete="RESTRICT"),
        nullable=False,
    )
    prerequisite_topic_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("topics.id", ondelete="RESTRICT"),
        nullable=False,
    )
    relationship_type: Mapped[PrerequisiteType] = mapped_column(
        Enum(
            PrerequisiteType,
            name="prerequisite_type",
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
        default=PrerequisiteType.REQUIRED,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )

    # Relationships
    topic: Mapped["Topic"] = relationship(
        "Topic",
        foreign_keys=[topic_id],
        back_populates="prerequisite_links",
    )
    prerequisite_topic: Mapped["Topic"] = relationship(
        "Topic",
        foreign_keys=[prerequisite_topic_id],
        back_populates="dependent_links",
    )


class TopicSkill(Base):
    """
    Maps a Topic to an existing canonical Skill in the shared Skill catalog
    without duplicating skill definitions.
    """

    __tablename__ = "topic_skills"
    __table_args__ = (
        UniqueConstraint(
            "topic_id",
            "skill_id",
            name="uq_topic_skills_topic_skill",
        ),
        Index("ix_topic_skills_topic_id", "topic_id"),
        Index("ix_topic_skills_skill_id", "skill_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    topic_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("topics.id", ondelete="CASCADE"),
        nullable=False,
    )
    skill_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("skills.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )

    # Relationships
    topic: Mapped["Topic"] = relationship("Topic", back_populates="topic_skills")
    skill: Mapped["Skill"] = relationship("Skill")


class LearningObjective(Base):
    """
    Specific learning objective under a Topic, optionally grounded in an existing Competency.
    Must not duplicate Competency identity.
    """

    __tablename__ = "learning_objectives"
    __table_args__ = (
        CheckConstraint(
            "length(trim(identifier)) > 0",
            name="ck_learning_objectives_identifier_not_empty",
        ),
        CheckConstraint(
            "identifier = lower(trim(identifier))",
            name="ck_learning_objectives_identifier_lowercase",
        ),
        CheckConstraint(
            "length(trim(title)) > 0",
            name="ck_learning_objectives_title_not_empty",
        ),
        CheckConstraint(
            "length(trim(description)) > 0",
            name="ck_learning_objectives_description_not_empty",
        ),
        Index(
            "uq_learning_objectives_identifier_lower",
            text("lower(trim(identifier))"),
            unique=True,
        ),
        Index("ix_learning_objectives_topic_id", "topic_id"),
        Index("ix_learning_objectives_competency_id", "competency_id"),
        Index("ix_learning_objectives_is_active", "is_active"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    topic_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("topics.id", ondelete="RESTRICT"),
        nullable=False,
    )
    competency_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("competencies.id", ondelete="RESTRICT"),
        nullable=True,
    )
    identifier: Mapped[str] = mapped_column(
        String(100), unique=True, nullable=False, index=True
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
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
    topic: Mapped["Topic"] = relationship("Topic", back_populates="learning_objectives")
    competency: Mapped["Competency | None"] = relationship("Competency")
