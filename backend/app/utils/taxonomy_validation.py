import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.skill import Skill
from app.models.taxonomy import (
    DisciplineSubject,
    EngineeringDiscipline,
    LearningObjective,
    Subject,
    Topic,
)


def validate_taxonomy_filters(
    db: Session,
    *,
    discipline_id: uuid.UUID | None = None,
    subject_id: uuid.UUID | None = None,
    topic_id: uuid.UUID | None = None,
    learning_objective_id: uuid.UUID | None = None,
    skill_id: uuid.UUID | None = None,
    include_inactive: bool = False,
    not_found_exc: type[Exception],
    validation_exc: type[Exception],
) -> None:
    """
    Validate existence/active-status (404 via `not_found_exc`) and hierarchical
    compatibility (422 via `validation_exc`) for optional taxonomy/skill filters.
    """
    if discipline_id is not None:
        disc = db.get(EngineeringDiscipline, discipline_id)
        if disc is None or (not include_inactive and not disc.is_active):
            raise not_found_exc(f"Engineering discipline '{discipline_id}' not found.")

    if subject_id is not None:
        subj = db.get(Subject, subject_id)
        if subj is None or (not include_inactive and not subj.is_active):
            raise not_found_exc(f"Subject '{subject_id}' not found.")
        if discipline_id is not None:
            link = db.execute(
                select(DisciplineSubject.id).where(
                    DisciplineSubject.discipline_id == discipline_id,
                    DisciplineSubject.subject_id == subject_id,
                )
            ).scalar_one_or_none()
            if link is None:
                raise validation_exc(
                    f"Subject '{subject_id}' does not belong to discipline '{discipline_id}'."
                )

    if topic_id is not None:
        topic = db.get(Topic, topic_id)
        if topic is None or (not include_inactive and not topic.is_active):
            raise not_found_exc(f"Topic '{topic_id}' not found.")
        topic_subj = db.get(Subject, topic.subject_id)
        if topic_subj is None or (not include_inactive and not topic_subj.is_active):
            raise not_found_exc(f"Topic '{topic_id}' not found.")
        if subject_id is not None and topic.subject_id != subject_id:
            raise validation_exc(
                f"Topic '{topic_id}' does not belong to subject '{subject_id}'."
            )
        if discipline_id is not None and subject_id is None:
            link = db.execute(
                select(DisciplineSubject.id).where(
                    DisciplineSubject.discipline_id == discipline_id,
                    DisciplineSubject.subject_id == topic.subject_id,
                )
            ).scalar_one_or_none()
            if link is None:
                raise validation_exc(
                    f"Topic '{topic_id}' does not belong to discipline '{discipline_id}'."
                )

    if learning_objective_id is not None:
        lo = db.get(LearningObjective, learning_objective_id)
        if lo is None or (not include_inactive and not lo.is_active):
            raise not_found_exc(
                f"Learning objective '{learning_objective_id}' not found."
            )
        if topic_id is not None and lo.topic_id != topic_id:
            raise validation_exc(
                f"Learning objective '{learning_objective_id}' does not belong to topic '{topic_id}'."
            )
        if topic_id is None and (subject_id is not None or discipline_id is not None):
            lo_topic = db.get(Topic, lo.topic_id)
            if lo_topic is None or (not include_inactive and not lo_topic.is_active):
                raise not_found_exc(
                    f"Learning objective '{learning_objective_id}' not found."
                )
            if subject_id is not None and lo_topic.subject_id != subject_id:
                raise validation_exc(
                    f"Learning objective '{learning_objective_id}' does not belong to subject '{subject_id}'."
                )
            if discipline_id is not None and subject_id is None:
                link = db.execute(
                    select(DisciplineSubject.id).where(
                        DisciplineSubject.discipline_id == discipline_id,
                        DisciplineSubject.subject_id == lo_topic.subject_id,
                    )
                ).scalar_one_or_none()
                if link is None:
                    raise validation_exc(
                        f"Learning objective '{learning_objective_id}' does not belong to discipline '{discipline_id}'."
                    )

    if skill_id is not None:
        skill_row = db.execute(
            select(Skill.id).where(Skill.id == skill_id)
        ).scalar_one_or_none()
        if skill_row is None:
            raise not_found_exc(f"Skill '{skill_id}' not found.")
