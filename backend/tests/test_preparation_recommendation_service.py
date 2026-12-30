import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, create_engine, event, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.db.session import Base
from app.models.candidate_claim import CandidateClaim, ClaimOrigin, ClaimType
from app.models.candidate_discipline import CandidateDiscipline
from app.models.candidate_profile import CandidateProfile
from app.models.candidate_skill import CandidateSkill, CandidateSkillEvidence
from app.models.candidate_target import CandidateTarget
from app.models.competency import Competency, CompetencyDimension
from app.models.evidence_item import EvidenceItem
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
from app.models.practice import (
    PracticeAttempt,
    PracticeAttemptStatus,
    PracticeEvaluation,
    PracticeItem,
    PracticeOutcome,
    PracticeQuestionType,
    PracticeSession,
    PracticeSessionItem,
    PracticeSessionStatus,
)
from app.models.resume import Resume
from app.models.resume_parse import ParseStatus, ResumeParse
from app.models.role_requirement import (
    RequirementImportance,
    RequirementSourceType,
    RequirementType,
    RoleRequirement,
)
from app.models.skill import Skill
from app.models.taxonomy import (
    DisciplineSubject,
    EngineeringDiscipline,
    LearningObjective,
    PrerequisiteType,
    Subject,
    Topic,
    TopicPrerequisite,
    TopicSkill,
)
from app.models.user import User
from app.models.verification_result import (
    VerificationOutcome,
    VerificationResult,
    VerificationType,
)
from app.schemas.recommendation import GapCategory
from app.services.preparation_recommendation_service import (
    PracticeGuidanceStatus,
    PreparationCoverageStatus,
    PreparationFilterNotFoundError,
    PreparationRecommendationService,
)
from app.services.recommendation_service import RecommendationService


def _sha256(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _sqlite_session(tmp_path: Path) -> tuple[Session, Engine]:
    db_file = tmp_path / "prep_service_test.db"
    engine = create_engine(f"sqlite:///{db_file.as_posix()}")

    @event.listens_for(engine, "connect")
    def _set_fk_pragma(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return session_local(), engine


def _add_attempt(
    db: Session,
    *,
    session: PracticeSession,
    user: User,
    item: PracticeItem,
    attempt_number: int,
    outcome: PracticeOutcome,
    submitted_at: datetime,
) -> None:
    is_obj = outcome != PracticeOutcome.SELF_COMPLETED
    att = PracticeAttempt(
        session_id=session.id,
        user_id=user.id,
        practice_item_id=item.id,
        attempt_number=attempt_number,
        status=PracticeAttemptStatus.EVALUATED,
        response_payload={"ans": "x"},
        submitted_at=submitted_at,
    )
    db.add(att)
    db.flush()
    db.add(
        PracticeEvaluation(
            attempt_id=att.id,
            outcome=outcome,
            is_objectively_evaluable=is_obj,
            counts_toward_practice_accuracy=is_obj,
            evaluator_version="v1",
            feedback_summary=outcome.value,
        )
    )


def test_formal_enrichment_preserves_phase5_and_excludes_ineligible_gaps(
    tmp_path: Path,
) -> None:
    db, engine = _sqlite_session(tmp_path)
    try:
        uid = uuid.uuid4().hex[:8]
        user = User(
            email=f"f1_{uid}@nextround.in",
            name="Formal User",
            hashed_password="pwd",
            username=f"f1_{uid}",
        )
        db.add(user)
        db.flush()

        profile = CandidateProfile(user_id=user.id)
        db.add(profile)
        db.flush()

        target = CandidateTarget(
            candidate_profile_id=profile.id,
            role_title="Backend Engineer",
            company="NextRound",
            is_active=True,
        )
        db.add(target)
        db.flush()

        # Resume in PROCESSING state -> triggers waiting state (AWAIT_RESUME_PARSE)
        # for supported skill_resume
        resume = Resume(
            user_id=user.id,
            version=1,
            original_filename="cv.pdf",
            storage_key=f"cv-{uid}.pdf",
            file_size=1024,
            mime_type="application/pdf",
        )
        db.add(resume)
        db.flush()
        db.add(
            ResumeParse(
                resume_id=resume.id,
                resume_version=1,
                parser_version="1.0",
                schema_version="1.0",
                status=ParseStatus.PROCESSING,
            )
        )

        skill_py = Skill(
            canonical_name=f"Python-{uid}", category="Language", aliases=[]
        )
        skill_unmapped_topic = Skill(
            canonical_name=f"Rust-{uid}", category="Language", aliases=[]
        )
        skill_qual = Skill(
            canonical_name=f"BTech-{uid}", category="Qualification", aliases=[]
        )
        skill_resume_wait = Skill(
            canonical_name=f"Docker-{uid}", category="Tool", aliases=[]
        )
        db.add_all([skill_py, skill_unmapped_topic, skill_qual, skill_resume_wait])
        db.flush()

        # Give skill_resume_wait SUPPORTED verification so it enters AWAIT_RESUME_PARSE waiting state
        cs_docker = CandidateSkill(user_id=user.id, skill_id=skill_resume_wait.id)
        db.add(cs_docker)
        db.flush()
        claim_docker = CandidateClaim(
            user_id=user.id,
            claim_type=ClaimType.SKILL,
            origin=ClaimOrigin.USER_DECLARED,
            claim_text="Docker",
        )
        db.add(claim_docker)
        db.flush()
        db.add(
            CandidateSkillEvidence(
                candidate_skill_id=cs_docker.id, candidate_claim_id=claim_docker.id
            )
        )
        db.add(
            VerificationResult(
                candidate_claim_id=claim_docker.id,
                verification_type=VerificationType.CLAIM_SUPPORT,
                method_version="1.0",
                outcome=VerificationOutcome.SUPPORTED,
                explanation="Supported",
            )
        )

        # Contradicted qualification -> ELIGIBILITY_GAP
        cs_qual = CandidateSkill(user_id=user.id, skill_id=skill_qual.id)
        db.add(cs_qual)
        db.flush()
        claim_qual = CandidateClaim(
            user_id=user.id,
            claim_type=ClaimType.SKILL,
            origin=ClaimOrigin.USER_DECLARED,
            claim_text="BTech",
        )
        db.add(claim_qual)
        db.flush()
        db.add(
            CandidateSkillEvidence(
                candidate_skill_id=cs_qual.id, candidate_claim_id=claim_qual.id
            )
        )
        db.add(
            VerificationResult(
                candidate_claim_id=claim_qual.id,
                verification_type=VerificationType.CLAIM_SUPPORT,
                method_version="1.0",
                outcome=VerificationOutcome.CONTRADICTED,
                explanation="Missing proof",
            )
        )

        req_py = RoleRequirement(
            candidate_target_id=target.id,
            skill_id=skill_py.id,
            requirement_text="Python proficiency",
            requirement_type=RequirementType.SKILL,
            importance=RequirementImportance.REQUIRED,
            source_type=RequirementSourceType.CURATED_ROLE,
        )
        req_rust = RoleRequirement(
            candidate_target_id=target.id,
            skill_id=skill_unmapped_topic.id,
            requirement_text="Rust systems",
            requirement_type=RequirementType.SKILL,
            importance=RequirementImportance.PREFERRED,
            source_type=RequirementSourceType.CURATED_ROLE,
        )
        req_qual = RoleRequirement(
            candidate_target_id=target.id,
            skill_id=skill_qual.id,
            requirement_text="B.Tech CS required",
            requirement_type=RequirementType.QUALIFICATION,
            importance=RequirementImportance.REQUIRED,
            source_type=RequirementSourceType.CURATED_ROLE,
        )
        req_wait = RoleRequirement(
            candidate_target_id=target.id,
            skill_id=skill_resume_wait.id,
            requirement_text="Docker experience",
            requirement_type=RequirementType.SKILL,
            importance=RequirementImportance.PREFERRED,
            source_type=RequirementSourceType.CURATED_ROLE,
        )
        req_unmapped = RoleRequirement(
            candidate_target_id=target.id,
            skill_id=None,
            requirement_text="Strong communication skills",
            requirement_type=RequirementType.OTHER,
            importance=RequirementImportance.UNSPECIFIED,
            source_type=RequirementSourceType.JOB_DESCRIPTION,
        )
        db.add_all([req_py, req_rust, req_qual, req_wait, req_unmapped])
        db.flush()

        # Taxonomy + resources for Python (both Competency->LO and TopicSkill fallback)
        disc = EngineeringDiscipline(
            identifier=f"cs-{uid}", name="CS", description="CS"
        )
        subj = Subject(identifier=f"prog-{uid}", name="Programming", description="Prog")
        db.add_all([disc, subj])
        db.flush()
        db.add(DisciplineSubject(discipline_id=disc.id, subject_id=subj.id))

        topic_lo = Topic(
            subject_id=subj.id,
            identifier=f"py-lo-{uid}",
            name="Python Memory",
            description="Memory",
            order_index=1,
        )
        topic_broad = Topic(
            subject_id=subj.id,
            identifier=f"py-broad-{uid}",
            name="Python Basics",
            description="Basics",
            order_index=0,
        )
        db.add_all([topic_lo, topic_broad])
        db.flush()
        db.add(TopicSkill(topic_id=topic_broad.id, skill_id=skill_py.id))

        comp = Competency(
            skill_id=skill_py.id,
            identifier=f"py-mem-{uid}",
            name="Memory Model",
            description="Memory",
            dimension=CompetencyDimension.KNOWLEDGE,
        )
        db.add(comp)
        db.flush()
        lo = LearningObjective(
            topic_id=topic_lo.id,
            competency_id=comp.id,
            identifier=f"lo-py-mem-{uid}",
            title="GC & References",
            description="GC",
        )
        db.add(lo)
        db.flush()

        # Materials: LO-specific WORKED_EXAMPLE vs topic-level EXPLANATION -> LO-specific wins
        sm_lo = StudyMaterial(
            topic_id=topic_lo.id,
            learning_objective_id=lo.id,
            identifier=f"sm-lo-{uid}",
            version=1,
            status=ContentStatus.PUBLISHED,
            material_type=StudyMaterialType.WORKED_EXAMPLE,
            title="LO Worked Example",
            summary="LO",
            body_markdown="# LO",
            difficulty=LearningDifficulty.INTERMEDIATE,
            order_index=5,
            content_hash=_sha256(f"smlo-{uid}"),
        )
        sm_broad = StudyMaterial(
            topic_id=topic_broad.id,
            learning_objective_id=None,
            identifier=f"sm-broad-{uid}",
            version=1,
            status=ContentStatus.PUBLISHED,
            material_type=StudyMaterialType.EXPLANATION,
            title="Broad Explanation",
            summary="Broad",
            body_markdown="# Broad",
            difficulty=LearningDifficulty.BEGINNER,
            order_index=0,
            content_hash=_sha256(f"smbr-{uid}"),
        )
        db.add_all([sm_lo, sm_broad])
        db.commit()

        phase5_report = RecommendationService(db).get_target_recommendations(
            user, target.id
        )
        prep_view = PreparationRecommendationService(
            db
        ).get_preparation_recommendations(user, include_general=False)

        assert prep_view.has_active_target is True
        assert prep_view.candidate_target_id == target.id
        assert (
            prep_view.total_formal_recommendations
            == phase5_report.total_recommendations
        )
        assert len(prep_view.formal_recommendations) == len(
            phase5_report.recommendations
        )

        by_req = {
            item.formal_recommendation.provenance.requirement_id: item
            for item in prep_view.formal_recommendations
        }

        # Exact Phase 5 preservation
        for orig, enriched in zip(
            phase5_report.recommendations, prep_view.formal_recommendations, strict=True
        ):
            assert enriched.formal_recommendation == orig

        # Eligible Python gap -> LO-matched topic first, LO-specific material first
        py_item = by_req[req_py.id]
        assert (
            py_item.preparation.coverage_status
            == PreparationCoverageStatus.RESOURCES_AVAILABLE
        )
        assert (
            py_item.preparation.practice_guidance_status
            == PracticeGuidanceStatus.NO_PRACTICE_ITEMS_AVAILABLE
        )
        assert [t.topic_id for t in py_item.preparation.mapped_topics] == [
            topic_lo.id,
            topic_broad.id,
        ]
        assert [m.id for m in py_item.preparation.study_materials] == [
            sm_lo.id,
            sm_broad.id,
        ]
        assert (
            py_item.preparation.study_materials[0].is_learning_objective_match is True
        )
        assert (
            py_item.preparation.study_materials[1].is_learning_objective_match is False
        )

        # Unmapped topic for Rust -> NO_MAPPED_TOPICS
        rust_item = by_req[req_rust.id]
        assert (
            rust_item.preparation.coverage_status
            == PreparationCoverageStatus.NO_MAPPED_TOPICS
        )
        assert rust_item.preparation.study_materials == []

        # Excluded categories -> NOT_APPLICABLE_FOR_GAP
        assert (
            by_req[req_qual.id].formal_recommendation.gap_category
            == GapCategory.ELIGIBILITY_GAP
        )
        assert (
            by_req[req_qual.id].preparation.coverage_status
            == PreparationCoverageStatus.NOT_APPLICABLE_FOR_GAP
        )
        assert (
            by_req[req_unmapped.id].formal_recommendation.gap_category
            == GapCategory.UNMAPPED_REQUIREMENT
        )
        assert (
            by_req[req_unmapped.id].preparation.coverage_status
            == PreparationCoverageStatus.NOT_APPLICABLE_FOR_GAP
        )

        # Waiting state -> WAITING_FOR_FORMAL_STATE
        assert by_req[req_wait.id].formal_recommendation.action.is_waiting_state is True
        assert (
            by_req[req_wait.id].preparation.coverage_status
            == PreparationCoverageStatus.WAITING_FOR_FORMAL_STATE
        )
    finally:
        db.close()
        engine.dispose()


def test_general_preparation_disciplines_prerequisites_and_ordering(
    tmp_path: Path,
) -> None:
    db, engine = _sqlite_session(tmp_path)
    try:
        uid = uuid.uuid4().hex[:8]
        user = User(
            email=f"g1_{uid}@nextround.in",
            name="Gen User",
            hashed_password="pwd",
            username=f"g1_{uid}",
        )
        db.add(user)
        db.flush()
        profile = CandidateProfile(user_id=user.id)
        db.add(profile)
        db.flush()

        svc = PreparationRecommendationService(db)

        # 1. No disciplines selected -> empty list + prompt (no invented defaults)
        empty_view = svc.get_preparation_recommendations(user)
        assert empty_view.has_active_target is False
        assert empty_view.selected_disciplines_count == 0
        assert empty_view.discipline_selection_prompt is not None
        assert empty_view.general_preparation == []

        # 2. Add two disciplines: disc_b (primary) and disc_a (secondary)
        disc_a = EngineeringDiscipline(
            identifier=f"a-ec-{uid}", name="Electronics", description="EC"
        )
        disc_b = EngineeringDiscipline(
            identifier=f"b-cs-{uid}", name="Computer Science", description="CS"
        )
        db.add_all([disc_a, disc_b])
        db.flush()
        db.add_all(
            [
                CandidateDiscipline(
                    candidate_profile_id=profile.id,
                    discipline_id=disc_a.id,
                    is_primary=False,
                ),
                CandidateDiscipline(
                    candidate_profile_id=profile.id,
                    discipline_id=disc_b.id,
                    is_primary=True,
                ),
            ]
        )

        subj_elective = Subject(
            identifier=f"s1-{uid}", name="Elective", description="Elective"
        )
        subj_core = Subject(identifier=f"s2-{uid}", name="Core", description="Core")
        subj_ec = Subject(identifier=f"s3-{uid}", name="Circuits", description="EC")
        db.add_all([subj_elective, subj_core, subj_ec])
        db.flush()
        db.add_all(
            [
                DisciplineSubject(
                    discipline_id=disc_b.id,
                    subject_id=subj_elective.id,
                    order_index=0,
                    is_core=False,
                ),
                DisciplineSubject(
                    discipline_id=disc_b.id,
                    subject_id=subj_core.id,
                    order_index=1,
                    is_core=True,
                ),
                DisciplineSubject(
                    discipline_id=disc_a.id,
                    subject_id=subj_ec.id,
                    order_index=0,
                    is_core=True,
                ),
            ]
        )

        # In subj_core: t_advanced has order_index=0, t_prereq has order_index=1,
        # but t_advanced REQUIRED t_prereq -> t_prereq must come before t_advanced!
        t_advanced = Topic(
            subject_id=subj_core.id,
            identifier=f"t-adv-{uid}",
            name="Advanced",
            description="Adv",
            order_index=0,
        )
        t_prereq = Topic(
            subject_id=subj_core.id,
            identifier=f"t-pre-{uid}",
            name="Prereq",
            description="Pre",
            order_index=1,
        )
        t_elective = Topic(
            subject_id=subj_elective.id,
            identifier=f"t-el-{uid}",
            name="Elective Topic",
            description="El",
            order_index=0,
        )
        t_ec = Topic(
            subject_id=subj_ec.id,
            identifier=f"t-ec-{uid}",
            name="EC Topic",
            description="EC",
            order_index=0,
        )
        db.add_all([t_advanced, t_prereq, t_elective, t_ec])
        db.flush()
        db.add(
            TopicPrerequisite(
                topic_id=t_advanced.id,
                prerequisite_topic_id=t_prereq.id,
                relationship_type=PrerequisiteType.REQUIRED,
            )
        )

        # External resources on t_prereq: test availability & access-type ordering + limit
        er_paid = ExternalResource(
            url=f"https://example.com/paid-{uid}",
            normalized_url=f"https://example.com/paid-{uid}",
            title="Paid Course",
            description="Paid",
            provider="P",
            resource_type=ExternalResourceType.COURSE,
            difficulty=LearningDifficulty.BEGINNER,
            access_type=ExternalAccessType.PAID,
            status=ContentStatus.PUBLISHED,
            availability_status=ResourceAvailabilityStatus.AVAILABLE,
        )
        er_free = ExternalResource(
            url=f"https://example.com/free-{uid}",
            normalized_url=f"https://example.com/free-{uid}",
            title="Free Docs",
            description="Free",
            provider="P",
            resource_type=ExternalResourceType.DOCUMENTATION,
            difficulty=LearningDifficulty.BEGINNER,
            access_type=ExternalAccessType.FREE,
            status=ContentStatus.PUBLISHED,
            availability_status=ResourceAvailabilityStatus.AVAILABLE,
        )
        er_unverified = ExternalResource(
            url=f"https://example.com/unv-{uid}",
            normalized_url=f"https://example.com/unv-{uid}",
            title="Unverified Free",
            description="Unv",
            provider="P",
            resource_type=ExternalResourceType.TUTORIAL,
            difficulty=LearningDifficulty.BEGINNER,
            access_type=ExternalAccessType.FREE,
            status=ContentStatus.PUBLISHED,
            availability_status=ResourceAvailabilityStatus.UNVERIFIED,
        )
        er_unavailable = ExternalResource(
            url=f"https://example.com/dead-{uid}",
            normalized_url=f"https://example.com/dead-{uid}",
            title="Dead",
            description="Dead",
            provider="P",
            resource_type=ExternalResourceType.TUTORIAL,
            difficulty=LearningDifficulty.BEGINNER,
            access_type=ExternalAccessType.FREE,
            status=ContentStatus.PUBLISHED,
            availability_status=ResourceAvailabilityStatus.UNAVAILABLE,
        )
        db.add_all([er_paid, er_free, er_unverified, er_unavailable])
        db.flush()
        db.add_all(
            [
                ExternalResourceTopic(
                    external_resource_id=er_paid.id, topic_id=t_prereq.id, order_index=0
                ),
                ExternalResourceTopic(
                    external_resource_id=er_free.id, topic_id=t_prereq.id, order_index=0
                ),
                ExternalResourceTopic(
                    external_resource_id=er_unverified.id,
                    topic_id=t_prereq.id,
                    order_index=0,
                ),
                ExternalResourceTopic(
                    external_resource_id=er_unavailable.id,
                    topic_id=t_prereq.id,
                    order_index=0,
                ),
            ]
        )
        db.commit()

        view = svc.get_preparation_recommendations(user, items_per_group_limit=2)
        assert view.selected_disciplines_count == 2
        assert view.discipline_selection_prompt is None
        assert [item.topic.topic_id for item in view.general_preparation] == [
            t_prereq.id,
            t_advanced.id,
            t_elective.id,
            t_ec.id,
        ]
        # Verify external resource ordering & limit (AVAILABLE+FREE, AVAILABLE+PAID; UNVERIFIED sliced out, UNAVAILABLE excluded)
        prereq_item = view.general_preparation[0]
        assert [r.resource_id for r in prereq_item.preparation.external_resources] == [
            er_free.id,
            er_paid.id,
        ]
        assert view.general_preparation[1].required_prerequisite_topic_ids == [
            t_prereq.id
        ]
    finally:
        db.close()
        engine.dispose()


def test_practice_guidance_states_and_no_formal_side_effects(tmp_path: Path) -> None:
    db, engine = _sqlite_session(tmp_path)
    try:
        uid = uuid.uuid4().hex[:8]
        now = datetime.now(UTC)
        user = User(
            email=f"p1_{uid}@nextround.in",
            name="Practice User",
            hashed_password="pwd",
            username=f"p1_{uid}",
        )
        db.add(user)
        db.flush()
        profile = CandidateProfile(user_id=user.id)
        db.add(profile)
        db.flush()

        target = CandidateTarget(
            candidate_profile_id=profile.id,
            role_title="SDE",
            is_active=True,
        )
        db.add(target)
        db.flush()

        disc = EngineeringDiscipline(
            identifier=f"cs-{uid}", name="CS", description="CS"
        )
        subj = Subject(identifier=f"algo-{uid}", name="Algo", description="Algo")
        db.add_all([disc, subj])
        db.flush()
        db.add(DisciplineSubject(discipline_id=disc.id, subject_id=subj.id))
        db.add(
            CandidateDiscipline(
                candidate_profile_id=profile.id, discipline_id=disc.id, is_primary=True
            )
        )

        # 6 topics for 6 practice states
        topics: dict[str, Topic] = {}
        for idx, key in enumerate(
            ["unstarted", "incorrect", "partial", "correct", "repeated", "self"]
        ):
            t = Topic(
                subject_id=subj.id,
                identifier=f"t-{key}-{uid}",
                name=key,
                description=key,
                order_index=idx,
            )
            db.add(t)
            topics[key] = t
        db.flush()

        # Connect 'correct' topic to a formal Skill + RoleRequirement to prove practice doesn't resolve formal gaps
        skill = Skill(canonical_name=f"Graphs-{uid}", category="CS", aliases=[])
        db.add(skill)
        db.flush()
        db.add(TopicSkill(topic_id=topics["correct"].id, skill_id=skill.id))
        req = RoleRequirement(
            candidate_target_id=target.id,
            skill_id=skill.id,
            requirement_text="Graphs",
            requirement_type=RequirementType.SKILL,
            importance=RequirementImportance.REQUIRED,
            source_type=RequirementSourceType.CURATED_ROLE,
        )
        db.add(req)
        db.flush()

        # Create practice items (including v1 archived + v2 published for 'incorrect')
        items: dict[str, PracticeItem] = {}
        for key in ["unstarted", "incorrect", "partial", "correct", "repeated"]:
            pi = PracticeItem(
                identifier=f"pi-{key}-{uid}",
                version=1,
                status=(
                    ContentStatus.ARCHIVED
                    if key == "incorrect"
                    else ContentStatus.PUBLISHED
                ),
                topic_id=topics[key].id,
                question_type=PracticeQuestionType.MCQ,
                title=f"Item {key}",
                prompt_markdown="Q?",
                difficulty=LearningDifficulty.BEGINNER,
                content_hash=_sha256(f"pi-{key}-{uid}"),
            )
            db.add(pi)
            items[key] = pi
        db.flush()

        pi_inc_v2 = PracticeItem(
            identifier=f"pi-incorrect-{uid}",
            version=2,
            status=ContentStatus.PUBLISHED,
            topic_id=topics["incorrect"].id,
            question_type=PracticeQuestionType.MCQ,
            title="Item incorrect v2",
            prompt_markdown="Q2?",
            difficulty=LearningDifficulty.BEGINNER,
            content_hash=_sha256(f"pi-inc-v2-{uid}"),
        )
        pi_correct_extra = PracticeItem(
            identifier=f"pi-correct-extra-{uid}",
            version=1,
            status=ContentStatus.PUBLISHED,
            topic_id=topics["correct"].id,
            question_type=PracticeQuestionType.MCQ,
            title="Item correct extra",
            prompt_markdown="Q extra?",
            difficulty=LearningDifficulty.INTERMEDIATE,
            content_hash=_sha256(f"pi-ce-{uid}"),
        )
        pi_self = PracticeItem(
            identifier=f"pi-self-{uid}",
            version=1,
            status=ContentStatus.PUBLISHED,
            topic_id=topics["self"].id,
            question_type=PracticeQuestionType.SELF_ASSESSED,
            title="Item self",
            prompt_markdown="Self?",
            difficulty=LearningDifficulty.BEGINNER,
            content_hash=_sha256(f"pi-self-{uid}"),
        )
        db.add_all([pi_inc_v2, pi_correct_extra, pi_self])
        db.flush()

        sess = PracticeSession(
            user_id=user.id,
            status=PracticeSessionStatus.ACTIVE,
            started_at=now - timedelta(days=2),
        )
        db.add(sess)
        db.flush()
        for idx, pi in enumerate(
            [
                items["incorrect"],
                pi_inc_v2,
                items["partial"],
                items["correct"],
                items["repeated"],
                pi_self,
            ]
        ):
            db.add(
                PracticeSessionItem(
                    session_id=sess.id, practice_item_id=pi.id, order_index=idx
                )
            )
        db.flush()

        # Incorrect: 1 attempt on archived v1 -> REVIEW_AND_RETRY_INCORRECT
        _add_attempt(
            db,
            session=sess,
            user=user,
            item=items["incorrect"],
            attempt_number=1,
            outcome=PracticeOutcome.INCORRECT,
            submitted_at=now - timedelta(hours=5),
        )
        # Partial: 1 attempt PARTIALLY_CORRECT -> PRACTICE_PARTIALLY_CORRECT
        _add_attempt(
            db,
            session=sess,
            user=user,
            item=items["partial"],
            attempt_number=1,
            outcome=PracticeOutcome.PARTIALLY_CORRECT,
            submitted_at=now - timedelta(hours=4),
        )
        # Correct: 1 attempt CORRECT (with extra unattempted item in same topic)
        _add_attempt(
            db,
            session=sess,
            user=user,
            item=items["correct"],
            attempt_number=1,
            outcome=PracticeOutcome.CORRECT,
            submitted_at=now - timedelta(hours=3),
        )
        # Repeated: 2 attempts without CORRECT -> REVISIT_CONCEPT_BEFORE_RETRY
        _add_attempt(
            db,
            session=sess,
            user=user,
            item=items["repeated"],
            attempt_number=1,
            outcome=PracticeOutcome.INCORRECT,
            submitted_at=now - timedelta(hours=2),
        )
        _add_attempt(
            db,
            session=sess,
            user=user,
            item=items["repeated"],
            attempt_number=2,
            outcome=PracticeOutcome.PARTIALLY_CORRECT,
            submitted_at=now - timedelta(hours=1),
        )
        # Self-assessed: SELF_COMPLETED -> SELF_ASSESSED_COMPLETED
        _add_attempt(
            db,
            session=sess,
            user=user,
            item=pi_self,
            attempt_number=1,
            outcome=PracticeOutcome.SELF_COMPLETED,
            submitted_at=now,
        )
        db.commit()

        # Snapshot formal table counts before service call
        before_cs = db.execute(select(func.count(CandidateSkill.id))).scalar_one()
        before_vr = db.execute(select(func.count(VerificationResult.id))).scalar_one()
        before_ei = db.execute(select(func.count(EvidenceItem.id))).scalar_one()

        executed_queries: list[str] = []

        def _count_query(
            _conn: Any,
            _cursor: Any,
            statement: str,
            _params: Any,
            _ctx: Any,
            _execmany: bool,
        ) -> None:
            executed_queries.append(statement)

        event.listen(engine, "before_cursor_execute", _count_query)
        try:
            view = PreparationRecommendationService(db).get_preparation_recommendations(
                user, items_per_group_limit=5
            )
        finally:
            event.remove(engine, "before_cursor_execute", _count_query)

        # Verify bounded constant queries (no per-topic N+1 across 6 topics)
        assert len(executed_queries) <= 30

        # Formal gap remains unresolved even though practice item is CORRECT
        assert len(view.formal_recommendations) == 1
        formal = view.formal_recommendations[0]
        assert formal.formal_recommendation.gap_category == GapCategory.EVIDENCE_GAP
        assert (
            formal.preparation.practice_guidance_status
            == PracticeGuidanceStatus.PRACTICE_CORRECT_ON_ATTEMPTED
        )
        # Unattempted item is ranked before already-correct item
        assert [p.id for p in formal.preparation.practice_items] == [
            pi_correct_extra.id,
            items["correct"].id,
        ]

        # Check all 6 general topics
        by_topic = {g.topic.topic_id: g for g in view.general_preparation}
        assert (
            by_topic[topics["unstarted"].id].preparation.practice_guidance_status
            == PracticeGuidanceStatus.PRACTICE_NOT_STARTED
        )
        assert (
            by_topic[topics["incorrect"].id].preparation.practice_guidance_status
            == PracticeGuidanceStatus.REVIEW_AND_RETRY_INCORRECT
        )
        assert (
            by_topic[topics["incorrect"].id].preparation.practice_items[0].id
            == pi_inc_v2.id
        )
        assert (
            by_topic[topics["incorrect"].id]
            .preparation.practice_items[0]
            .incorrect_attempts
            == 1
        )
        assert (
            by_topic[topics["partial"].id].preparation.practice_guidance_status
            == PracticeGuidanceStatus.PRACTICE_PARTIALLY_CORRECT
        )
        assert (
            by_topic[topics["correct"].id].preparation.practice_guidance_status
            == PracticeGuidanceStatus.PRACTICE_CORRECT_ON_ATTEMPTED
        )
        assert (
            by_topic[topics["repeated"].id].preparation.practice_guidance_status
            == PracticeGuidanceStatus.REVISIT_CONCEPT_BEFORE_RETRY
        )
        self_prep = by_topic[topics["self"].id].preparation
        assert (
            self_prep.practice_guidance_status
            == PracticeGuidanceStatus.SELF_ASSESSED_COMPLETED
        )
        assert self_prep.practice_items[0].correct_attempts == 0
        assert self_prep.practice_items[0].self_assessed_completed is True

        # Zero mutations to formal competency/evidence tables
        assert (
            db.execute(select(func.count(CandidateSkill.id))).scalar_one() == before_cs
        )
        assert (
            db.execute(select(func.count(VerificationResult.id))).scalar_one()
            == before_vr
        )
        assert db.execute(select(func.count(EvidenceItem.id))).scalar_one() == before_ei
    finally:
        db.close()
        engine.dispose()


def test_discipline_filter_selected_unselected_and_inactive(tmp_path: Path) -> None:
    db, engine = _sqlite_session(tmp_path)
    try:
        uid = uuid.uuid4().hex[:8]
        user = User(
            email=f"df_{uid}@nextround.in",
            name="Filter User",
            hashed_password="pwd",
            username=f"df_{uid}",
        )
        db.add(user)
        db.flush()
        profile = CandidateProfile(user_id=user.id)
        db.add(profile)
        db.flush()

        disc_selected = EngineeringDiscipline(
            identifier=f"cs-{uid}", name="CS", description="CS", is_active=True
        )
        disc_unselected = EngineeringDiscipline(
            identifier=f"me-{uid}", name="ME", description="ME", is_active=True
        )
        disc_inactive = EngineeringDiscipline(
            identifier=f"old-{uid}", name="Old", description="Old", is_active=False
        )
        db.add_all([disc_selected, disc_unselected, disc_inactive])
        db.flush()
        db.add(
            CandidateDiscipline(
                candidate_profile_id=profile.id,
                discipline_id=disc_selected.id,
                is_primary=True,
            )
        )

        subj_cs = Subject(identifier=f"cs-subj-{uid}", name="CS Subj", description="CS")
        subj_me = Subject(identifier=f"me-subj-{uid}", name="ME Subj", description="ME")
        db.add_all([subj_cs, subj_me])
        db.flush()
        db.add_all(
            [
                DisciplineSubject(
                    discipline_id=disc_selected.id, subject_id=subj_cs.id
                ),
                DisciplineSubject(
                    discipline_id=disc_unselected.id, subject_id=subj_me.id
                ),
            ]
        )
        topic_cs = Topic(
            subject_id=subj_cs.id,
            identifier=f"t-cs-{uid}",
            name="CS Topic",
            description="CS",
        )
        topic_me = Topic(
            subject_id=subj_me.id,
            identifier=f"t-me-{uid}",
            name="ME Topic",
            description="ME",
        )
        db.add_all([topic_cs, topic_me])
        db.commit()

        svc = PreparationRecommendationService(db)

        # 1. Selected active discipline returns its topics
        selected_view = svc.get_preparation_recommendations(
            user, discipline_id=disc_selected.id
        )
        assert [g.topic.topic_id for g in selected_view.general_preparation] == [
            topic_cs.id
        ]

        # 2. Unselected-but-active discipline returns empty general preparation
        unselected_view = svc.get_preparation_recommendations(
            user, discipline_id=disc_unselected.id
        )
        assert unselected_view.general_preparation == []
        assert unselected_view.total_general_topics == 0

        # 3. Inactive discipline raises PreparationFilterNotFoundError
        with pytest.raises(PreparationFilterNotFoundError):
            svc.get_preparation_recommendations(user, discipline_id=disc_inactive.id)
    finally:
        db.close()
        engine.dispose()


def test_topic_analytics_beyond_100_global_rollups(tmp_path: Path) -> None:
    db, engine = _sqlite_session(tmp_path)
    try:
        uid = uuid.uuid4().hex[:8]
        now = datetime.now(UTC)
        user = User(
            email=f"t100_{uid}@nextround.in",
            name="Scale User",
            hashed_password="pwd",
            username=f"t100_{uid}",
        )
        db.add(user)
        db.flush()
        profile = CandidateProfile(user_id=user.id)
        db.add(profile)
        db.flush()

        disc = EngineeringDiscipline(
            identifier=f"cs-{uid}", name="CS", description="CS", is_active=True
        )
        subj_early = Subject(
            identifier=f"aaa-other-{uid}", name="Other", description="Other"
        )
        subj_target = Subject(
            identifier=f"zzz-target-{uid}", name="Target", description="Target"
        )
        db.add_all([disc, subj_early, subj_target])
        db.flush()
        db.add(DisciplineSubject(discipline_id=disc.id, subject_id=subj_target.id))
        db.add(
            CandidateDiscipline(
                candidate_profile_id=profile.id,
                discipline_id=disc.id,
                is_primary=True,
            )
        )

        # 105 active topics sorting before zzz-target in global rollups
        db.add_all(
            [
                Topic(
                    subject_id=subj_early.id,
                    identifier=f"early-{i:03d}-{uid}",
                    name=f"Early {i}",
                    description="Early",
                    order_index=i,
                )
                for i in range(105)
            ]
        )
        target_topic = Topic(
            subject_id=subj_target.id,
            identifier=f"t-late-{uid}",
            name="Late Topic",
            description="Late",
            order_index=0,
        )
        db.add(target_topic)
        db.flush()

        pi = PracticeItem(
            identifier=f"pi-late-{uid}",
            version=1,
            status=ContentStatus.PUBLISHED,
            topic_id=target_topic.id,
            question_type=PracticeQuestionType.MCQ,
            title="Late MCQ",
            prompt_markdown="Q?",
            difficulty=LearningDifficulty.BEGINNER,
            content_hash=_sha256(f"pi-late-{uid}"),
        )
        db.add(pi)
        db.flush()

        sess = PracticeSession(
            user_id=user.id,
            status=PracticeSessionStatus.ACTIVE,
            started_at=now - timedelta(hours=1),
        )
        db.add(sess)
        db.flush()
        db.add(
            PracticeSessionItem(
                session_id=sess.id, practice_item_id=pi.id, order_index=0
            )
        )
        db.flush()
        _add_attempt(
            db,
            session=sess,
            user=user,
            item=pi,
            attempt_number=1,
            outcome=PracticeOutcome.CORRECT,
            submitted_at=now,
        )
        db.commit()

        view = PreparationRecommendationService(db).get_preparation_recommendations(
            user
        )
        assert len(view.general_preparation) == 1
        item = view.general_preparation[0]
        assert item.topic.topic_id == target_topic.id
        assert item.practice_summary is not None
        assert item.practice_summary.objective_attempts_total == 1
        assert item.practice_summary.correct_attempts == 1
        assert item.practice_summary.objective_attempt_accuracy == 1.0
    finally:
        db.close()
        engine.dispose()
