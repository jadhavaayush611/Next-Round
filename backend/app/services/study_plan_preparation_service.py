"""Service for materializing preparation recommendations into editable study plans."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.learning_content import ContentStatus, ResourceAvailabilityStatus
from app.models.role_requirement import RequirementImportance
from app.models.study_plan import (
    PlannedActivity,
    PlannedActivityStatus,
    PlannedActivityType,
    StudyPlan,
    StudyPlanTopic,
    StudyPlanTopicStatus,
)
from app.models.user import User
from app.repositories.study_plan import StudyPlanRepository
from app.schemas.recommendation import GapCategory
from app.schemas.study_plan import PreparationPlanMode
from app.services.preparation_recommendation_service import (
    PreparationFilterNotFoundError,
    PreparationGuidanceView,
    PreparationRecommendationService,
    PreparationTargetNotFoundError,
    PreparationValidationError,
)
from app.services.study_plan_service import (
    StudyPlanConflictError,
    StudyPlanService,
    StudyPlanTopicCatalogNotFoundError,
    StudyPlanValidationError,
    StudyPlanView,
)


@dataclass(frozen=True)
class _PlannedActivityCandidate:
    activity_type: PlannedActivityType
    activity_reference_id: uuid.UUID
    estimated_minutes: int | None


@dataclass(frozen=True)
class _TopicMaterializationSpec:
    topic_id: uuid.UUID
    activities: list[_PlannedActivityCandidate]


@dataclass(frozen=True)
class StudyPlanImportPreparationResult:
    """Result of idempotently importing preparation recommendations into a StudyPlan."""

    added_topics_count: int
    reused_topics_count: int
    added_activities_count: int
    skipped_duplicate_activities_count: int
    plan: StudyPlanView


class StudyPlanPreparationService:
    """
    Turns read-only PreparationRecommendationService outputs into candidate-owned,
    editable StudyPlan, StudyPlanTopic, and PlannedActivity records.

    Invariants:
    - Generation/import is a one-time materialization: StudyPlan has no target FK
      and does not retain a structured link to CandidateTarget.
    - Never mutates Phase 5 or Phase 6.6 recommendation semantics.
    - Never creates formal assessment, evidence, verification, or CandidateSkill records.
    - Never marks topics or activities completed automatically.
    - Import locks the parent StudyPlan (ACTIVE/PAUSED only) and preserves existing
      topics, statuses, completion timestamps, and historical catalog references.
    """

    def __init__(self, db: Session) -> None:
        self.db = db
        self.study_plan_service = StudyPlanService(db)
        self.study_plan_repo = StudyPlanRepository(db)
        self.prep_service = PreparationRecommendationService(db)

    def create_from_preparation(
        self,
        user: User,
        *,
        title: str,
        description: str | None = None,
        start_date: date | None = None,
        target_date: date | None = None,
        weekly_study_minutes: int | None = None,
        mode: PreparationPlanMode = PreparationPlanMode.COMBINED,
        target_id: uuid.UUID | None = None,
        discipline_id: uuid.UUID | None = None,
        subject_id: uuid.UUID | None = None,
        topic_id: uuid.UUID | None = None,
        gap_category: GapCategory | None = None,
        importance: RequirementImportance | None = None,
        selected_topic_ids: list[uuid.UUID] | None = None,
        include_study_materials: bool = True,
        include_external_resources: bool = True,
        include_practice_items: bool = True,
        items_per_group_limit: int = 3,
        default_week_number: int = 1,
    ) -> StudyPlanView:
        """Create a new editable StudyPlan populated from preparation recommendations."""
        profile = self.study_plan_service._require_profile(user.id)
        cleaned_title = self.study_plan_service._validate_title(title)
        cleaned_desc = self.study_plan_service._validate_description(description)
        self.study_plan_service._validate_weekly_minutes(weekly_study_minutes)
        if default_week_number < 1:
            raise StudyPlanValidationError("default_week_number must be at least 1.")

        specs = self._collect_materialization_specs(
            user,
            mode=mode,
            target_id=target_id,
            discipline_id=discipline_id,
            subject_id=subject_id,
            topic_id=topic_id,
            gap_category=gap_category,
            importance=importance,
            selected_topic_ids=selected_topic_ids,
            include_study_materials=include_study_materials,
            include_external_resources=include_external_resources,
            include_practice_items=include_practice_items,
            items_per_group_limit=items_per_group_limit,
        )

        now = datetime.now(UTC)
        plan = StudyPlan(
            candidate_profile_id=profile.id,
            title=cleaned_title,
            description=cleaned_desc,
            start_date=start_date if start_date is not None else now.date(),
            target_date=target_date,
            weekly_study_minutes=weekly_study_minutes,
            created_at=now,
            updated_at=now,
        )

        try:
            self.study_plan_repo.add_plan(plan)
            self.db.flush()

            for order_idx, spec in enumerate(specs):
                plan_topic = StudyPlanTopic(
                    study_plan_id=plan.id,
                    topic_id=spec.topic_id,
                    order_index=order_idx,
                    status=StudyPlanTopicStatus.NOT_STARTED,
                    created_at=now,
                    updated_at=now,
                )
                self.study_plan_repo.add_plan_topic(plan_topic)
                self.db.flush()

                for act in spec.activities:
                    self.study_plan_repo.add_activity(
                        PlannedActivity(
                            study_plan_topic_id=plan_topic.id,
                            activity_type=act.activity_type,
                            activity_reference_id=act.activity_reference_id,
                            week_number=default_week_number,
                            estimated_minutes=act.estimated_minutes,
                            status=PlannedActivityStatus.PLANNED,
                            candidate_completed_at=None,
                            created_at=now,
                            updated_at=now,
                        )
                    )

            self.db.flush()
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        loaded = self.study_plan_repo.get_candidate_plan(
            plan.id, profile.id, include_children=True
        )
        assert loaded is not None
        return self.study_plan_service._build_plan_view(loaded)

    def import_from_preparation(
        self,
        user: User,
        plan_id: uuid.UUID,
        *,
        mode: PreparationPlanMode = PreparationPlanMode.COMBINED,
        target_id: uuid.UUID | None = None,
        discipline_id: uuid.UUID | None = None,
        subject_id: uuid.UUID | None = None,
        topic_id: uuid.UUID | None = None,
        gap_category: GapCategory | None = None,
        importance: RequirementImportance | None = None,
        selected_topic_ids: list[uuid.UUID] | None = None,
        include_study_materials: bool = True,
        include_external_resources: bool = True,
        include_practice_items: bool = True,
        items_per_group_limit: int = 3,
        default_week_number: int = 1,
    ) -> StudyPlanImportPreparationResult:
        """Idempotently merge preparation recommendations into an ACTIVE/PAUSED StudyPlan."""
        profile = self.study_plan_service._require_profile(user.id)
        if default_week_number < 1:
            raise StudyPlanValidationError("default_week_number must be at least 1.")

        added_topics_count = 0
        reused_topics_count = 0
        added_activities_count = 0
        skipped_duplicate_activities_count = 0

        try:
            plan = self.study_plan_service._lock_mutable_plan(plan_id, profile.id)
            specs = self._collect_materialization_specs(
                user,
                mode=mode,
                target_id=target_id,
                discipline_id=discipline_id,
                subject_id=subject_id,
                topic_id=topic_id,
                gap_category=gap_category,
                importance=importance,
                selected_topic_ids=selected_topic_ids,
                include_study_materials=include_study_materials,
                include_external_resources=include_external_resources,
                include_practice_items=include_practice_items,
                items_per_group_limit=items_per_group_limit,
            )

            existing_topics = list(
                self.db.execute(
                    select(StudyPlanTopic).where(
                        StudyPlanTopic.study_plan_id == plan.id
                    )
                )
                .scalars()
                .all()
            )
            existing_by_topic_id: dict[uuid.UUID, StudyPlanTopic] = {
                pt.topic_id: pt for pt in existing_topics
            }

            existing_topic_ids = [pt.id for pt in existing_topics]
            existing_activity_keys: set[
                tuple[uuid.UUID, PlannedActivityType, uuid.UUID]
            ] = set()
            if existing_topic_ids:
                existing_acts = (
                    self.db.execute(
                        select(PlannedActivity).where(
                            PlannedActivity.study_plan_topic_id.in_(existing_topic_ids)
                        )
                    )
                    .scalars()
                    .all()
                )
                for ea in existing_acts:
                    existing_activity_keys.add(
                        (
                            ea.study_plan_topic_id,
                            ea.activity_type,
                            ea.activity_reference_id,
                        )
                    )

            max_order = self.db.execute(
                select(func.max(StudyPlanTopic.order_index)).where(
                    StudyPlanTopic.study_plan_id == plan.id
                )
            ).scalar_one()
            next_order = 0 if max_order is None else int(max_order) + 1

            now = datetime.now(UTC)
            for spec in specs:
                plan_topic = existing_by_topic_id.get(spec.topic_id)
                if plan_topic is not None:
                    reused_topics_count += 1
                else:
                    plan_topic = StudyPlanTopic(
                        study_plan_id=plan.id,
                        topic_id=spec.topic_id,
                        order_index=next_order,
                        status=StudyPlanTopicStatus.NOT_STARTED,
                        created_at=now,
                        updated_at=now,
                    )
                    self.study_plan_repo.add_plan_topic(plan_topic)
                    self.db.flush()
                    existing_by_topic_id[spec.topic_id] = plan_topic
                    next_order += 1
                    added_topics_count += 1

                for act in spec.activities:
                    act_key = (
                        plan_topic.id,
                        act.activity_type,
                        act.activity_reference_id,
                    )
                    if act_key in existing_activity_keys:
                        skipped_duplicate_activities_count += 1
                        continue
                    self.study_plan_repo.add_activity(
                        PlannedActivity(
                            study_plan_topic_id=plan_topic.id,
                            activity_type=act.activity_type,
                            activity_reference_id=act.activity_reference_id,
                            week_number=default_week_number,
                            estimated_minutes=act.estimated_minutes,
                            status=PlannedActivityStatus.PLANNED,
                            candidate_completed_at=None,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                    existing_activity_keys.add(act_key)
                    added_activities_count += 1

            plan.updated_at = now
            self.db.flush()
            self.db.commit()
        except IntegrityError as exc:
            self.db.rollback()
            if self.study_plan_service._is_duplicate_plan_topic_conflict(exc):
                raise StudyPlanConflictError(
                    "Topic is already present in this study plan."
                ) from exc
            raise
        except Exception:
            self.db.rollback()
            raise

        loaded = self.study_plan_repo.get_candidate_plan(
            plan.id, profile.id, include_children=True
        )
        assert loaded is not None
        return StudyPlanImportPreparationResult(
            added_topics_count=added_topics_count,
            reused_topics_count=reused_topics_count,
            added_activities_count=added_activities_count,
            skipped_duplicate_activities_count=skipped_duplicate_activities_count,
            plan=self.study_plan_service._build_plan_view(loaded),
        )

    def _collect_materialization_specs(
        self,
        user: User,
        *,
        mode: PreparationPlanMode,
        target_id: uuid.UUID | None,
        discipline_id: uuid.UUID | None,
        subject_id: uuid.UUID | None,
        topic_id: uuid.UUID | None,
        gap_category: GapCategory | None,
        importance: RequirementImportance | None,
        selected_topic_ids: list[uuid.UUID] | None,
        include_study_materials: bool,
        include_external_resources: bool,
        include_practice_items: bool,
        items_per_group_limit: int,
    ) -> list[_TopicMaterializationSpec]:
        if mode == PreparationPlanMode.GENERAL and target_id is not None:
            raise StudyPlanValidationError(
                "target_id cannot be supplied when mode is GENERAL."
            )
        if selected_topic_ids is not None and len(selected_topic_ids) == 0:
            raise StudyPlanValidationError(
                "selected_topic_ids cannot be empty when provided."
            )
        if items_per_group_limit < 1 or items_per_group_limit > 10:
            raise StudyPlanValidationError(
                "items_per_group_limit must be between 1 and 10."
            )

        include_general = mode in (
            PreparationPlanMode.GENERAL,
            PreparationPlanMode.COMBINED,
        )
        effective_target_id = None if mode == PreparationPlanMode.GENERAL else target_id

        page_size = 50
        try:
            prep = self.prep_service.get_preparation_recommendations(
                user,
                target_id=effective_target_id,
                include_general=include_general,
                discipline_id=discipline_id,
                subject_id=subject_id,
                topic_id=topic_id,
                gap_category=gap_category
                if mode != PreparationPlanMode.GENERAL
                else None,
                importance=importance if mode != PreparationPlanMode.GENERAL else None,
                items_per_group_limit=items_per_group_limit,
                limit=page_size,
                offset=0,
            )

            all_formal_recs = list(prep.formal_recommendations)
            if mode in (
                PreparationPlanMode.FORMAL_TARGET,
                PreparationPlanMode.COMBINED,
            ):
                formal_offset = page_size
                while formal_offset < prep.total_formal_recommendations:
                    next_formal = self.prep_service.get_preparation_recommendations(
                        user,
                        target_id=effective_target_id,
                        include_general=False,
                        discipline_id=discipline_id,
                        subject_id=subject_id,
                        topic_id=topic_id,
                        gap_category=gap_category,
                        importance=importance,
                        items_per_group_limit=items_per_group_limit,
                        limit=page_size,
                        offset=formal_offset,
                    )
                    if not next_formal.formal_recommendations:
                        break
                    all_formal_recs.extend(next_formal.formal_recommendations)
                    formal_offset += page_size

            all_general_items = list(prep.general_preparation)
            if include_general:
                gen_offset = page_size
                while gen_offset < prep.total_general_topics:
                    next_gen = self.prep_service.get_preparation_recommendations(
                        user,
                        target_id=None,
                        include_general=True,
                        discipline_id=discipline_id,
                        subject_id=subject_id,
                        topic_id=topic_id,
                        gap_category=None,
                        importance=None,
                        items_per_group_limit=items_per_group_limit,
                        limit=page_size,
                        offset=gen_offset,
                    )
                    if not next_gen.general_preparation:
                        break
                    all_general_items.extend(next_gen.general_preparation)
                    gen_offset += page_size
        except (PreparationTargetNotFoundError, PreparationFilterNotFoundError) as exc:
            raise StudyPlanTopicCatalogNotFoundError(str(exc)) from exc
        except PreparationValidationError as exc:
            raise StudyPlanValidationError(str(exc)) from exc

        if mode == PreparationPlanMode.FORMAL_TARGET and not prep.has_active_target:
            raise StudyPlanValidationError(
                "FORMAL_TARGET mode requires an active or explicitly specified candidate target."
            )

        selected_set = (
            set(selected_topic_ids) if selected_topic_ids is not None else None
        )
        topic_order: list[uuid.UUID] = []
        raw_activities_by_topic: dict[uuid.UUID, list[_PlannedActivityCandidate]] = {}

        def _register_topic(tid: uuid.UUID) -> None:
            if tid not in raw_activities_by_topic:
                topic_order.append(tid)
                raw_activities_by_topic[tid] = []

        def _append_guidance_resources(
            allowed_topic_ids: set[uuid.UUID],
            guidance: PreparationGuidanceView,
        ) -> None:
            if include_study_materials:
                for sm in guidance.study_materials:
                    if sm.topic_id in allowed_topic_ids:
                        raw_activities_by_topic[sm.topic_id].append(
                            _PlannedActivityCandidate(
                                activity_type=PlannedActivityType.STUDY_MATERIAL,
                                activity_reference_id=sm.id,
                                estimated_minutes=sm.estimated_minutes,
                            )
                        )
            if include_external_resources:
                for er in guidance.external_resources:
                    if (
                        er.topic_id in allowed_topic_ids
                        and er.availability_status
                        != ResourceAvailabilityStatus.UNAVAILABLE
                    ):
                        raw_activities_by_topic[er.topic_id].append(
                            _PlannedActivityCandidate(
                                activity_type=PlannedActivityType.EXTERNAL_RESOURCE,
                                activity_reference_id=er.resource_id,
                                estimated_minutes=None,
                            )
                        )
            if include_practice_items:
                for pi in guidance.practice_items:
                    if pi.topic_id in allowed_topic_ids:
                        raw_activities_by_topic[pi.topic_id].append(
                            _PlannedActivityCandidate(
                                activity_type=PlannedActivityType.PRACTICE_ITEM,
                                activity_reference_id=pi.id,
                                estimated_minutes=pi.estimated_minutes,
                            )
                        )

        # 1. Formal target recommendations (FORMAL_TARGET or COMBINED)
        if mode in (PreparationPlanMode.FORMAL_TARGET, PreparationPlanMode.COMBINED):
            for rec_view in all_formal_recs:
                matched_topic_ids: set[uuid.UUID] = set()
                for t_ctx in rec_view.preparation.mapped_topics:
                    if topic_id is not None and t_ctx.topic_id != topic_id:
                        continue
                    if subject_id is not None and t_ctx.subject_id != subject_id:
                        continue
                    if discipline_id is not None and not any(
                        d.discipline_id == discipline_id for d in t_ctx.disciplines
                    ):
                        continue
                    if selected_set is not None and t_ctx.topic_id not in selected_set:
                        continue
                    _register_topic(t_ctx.topic_id)
                    matched_topic_ids.add(t_ctx.topic_id)
                if matched_topic_ids:
                    _append_guidance_resources(matched_topic_ids, rec_view.preparation)

        # 2. General preparation recommendations (GENERAL or COMBINED)
        if mode in (PreparationPlanMode.GENERAL, PreparationPlanMode.COMBINED):
            for gen_item in all_general_items:
                tid = gen_item.topic.topic_id
                if selected_set is not None and tid not in selected_set:
                    continue
                _register_topic(tid)
                _append_guidance_resources({tid}, gen_item.preparation)

        if not topic_order:
            raise StudyPlanValidationError(
                "No eligible preparation topics matched the requested selection."
            )

        # Validate active topics & filter eligible catalog items in a batch
        self.study_plan_service._validate_active_topics(topic_order)
        all_sm_ids: list[uuid.UUID] = []
        all_er_ids: list[uuid.UUID] = []
        all_pi_ids: list[uuid.UUID] = []
        for tid in topic_order:
            for act in raw_activities_by_topic[tid]:
                if act.activity_type == PlannedActivityType.STUDY_MATERIAL:
                    all_sm_ids.append(act.activity_reference_id)
                elif act.activity_type == PlannedActivityType.EXTERNAL_RESOURCE:
                    all_er_ids.append(act.activity_reference_id)
                else:
                    all_pi_ids.append(act.activity_reference_id)

        batch = self.study_plan_repo.fetch_catalog_references_batch(
            study_material_ids=all_sm_ids,
            external_resource_ids=all_er_ids,
            practice_item_ids=all_pi_ids,
        )

        specs: list[_TopicMaterializationSpec] = []
        for tid in topic_order:
            seen_acts: set[tuple[PlannedActivityType, uuid.UUID]] = set()
            eligible_acts: list[_PlannedActivityCandidate] = []
            group_counts: dict[PlannedActivityType, int] = {
                PlannedActivityType.STUDY_MATERIAL: 0,
                PlannedActivityType.EXTERNAL_RESOURCE: 0,
                PlannedActivityType.PRACTICE_ITEM: 0,
            }
            for act in raw_activities_by_topic[tid]:
                key = (act.activity_type, act.activity_reference_id)
                if key in seen_acts:
                    continue
                if group_counts[act.activity_type] >= items_per_group_limit:
                    continue
                if not self._is_eligible_catalog_item(tid, act, batch):
                    continue
                seen_acts.add(key)
                group_counts[act.activity_type] += 1
                eligible_acts.append(act)
            specs.append(
                _TopicMaterializationSpec(topic_id=tid, activities=eligible_acts)
            )

        return specs

    @staticmethod
    def _is_eligible_catalog_item(
        topic_id: uuid.UUID,
        act: _PlannedActivityCandidate,
        batch: object,
    ) -> bool:
        from app.repositories.study_plan import CatalogReferenceBatch

        assert isinstance(batch, CatalogReferenceBatch)
        if act.activity_type == PlannedActivityType.STUDY_MATERIAL:
            sm = batch.study_materials.get(act.activity_reference_id)
            return (
                sm is not None
                and sm.topic_id == topic_id
                and sm.status == ContentStatus.PUBLISHED
            )
        if act.activity_type == PlannedActivityType.EXTERNAL_RESOURCE:
            er = batch.external_resources.get(act.activity_reference_id)
            return (
                er is not None
                and er.status == ContentStatus.PUBLISHED
                and er.availability_status != ResourceAvailabilityStatus.UNAVAILABLE
                and topic_id in er.topic_ids
            )
        pi = batch.practice_items.get(act.activity_reference_id)
        return (
            pi is not None
            and pi.topic_id == topic_id
            and pi.status == ContentStatus.PUBLISHED
        )
