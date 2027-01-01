"""Query-count and behavioral parity regression tests for Phase 6.8 Stage 5.1."""

import uuid
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from app.models.assessment_definition import (
    AssessmentDefinition,
    AssessmentDifficulty,
    AssessmentStatus,
    AssessmentType,
)
from app.models.assessment_task import AssessmentTask, TaskType
from app.models.candidate_claim import CandidateClaim, ClaimOrigin, ClaimType
from app.models.candidate_skill import CandidateSkill, CandidateSkillEvidence
from app.models.competency import Competency, CompetencyDimension
from app.models.evidence_item import EvidenceItem, EvidenceType
from app.models.evidence_source import (
    AccessMode,
    EvidenceSource,
    EvidenceSourceStatus,
    EvidenceSourceType,
)
from app.models.skill import Skill
from app.models.taxonomy import Subject, Topic
from app.models.user import User
from app.models.verification_result import (
    VerificationOutcome,
    VerificationResult,
    VerificationType,
)
from app.services.assessment_catalog_service import AssessmentCatalogService
from app.services.candidate_skill_coverage_service import (
    CandidateSkillCoverageService,
)
from app.services.claim_evidence_matching_service import (
    ClaimEvidenceMatchingService,
)
from app.services.study_plan_service import (
    StudyPlanService,
    StudyPlanTopicCatalogNotFoundError,
)


@contextmanager
def count_sql_queries(db: Session) -> Generator[list[str], None, None]:
    """Record SQL statements executed on the session's bound engine/connection."""
    queries: list[str] = []
    bind = db.get_bind()

    def _before_cursor_execute(
        conn: object,
        cursor: object,
        statement: str,
        parameters: object,
        context: object,
        executemany: bool,
    ) -> None:
        queries.append(statement)

    event.listen(bind, "before_cursor_execute", _before_cursor_execute)
    try:
        yield queries
    finally:
        event.remove(bind, "before_cursor_execute", _before_cursor_execute)


def _measure[T](db: Session, fn: Callable[[], T]) -> tuple[T, list[str]]:
    db.expire_all()
    with count_sql_queries(db) as queries:
        result = fn()
    return result, queries


# =============================================================================
# P1: Assessment Catalog Listing Query-Count & Ordering
# =============================================================================


def _seed_published_assessment(
    db: Session,
    *,
    identifier: str,
    title: str,
    competency: Competency,
    task_count: int,
    version: int = 1,
    status: AssessmentStatus = AssessmentStatus.PUBLISHED,
    description_tag: str = "",
) -> AssessmentDefinition:
    defn = AssessmentDefinition(
        identifier=identifier,
        version=version,
        title=title,
        description=f"Description for {title} {description_tag}".strip(),
        assessment_type=AssessmentType.PRACTICAL_CODING,
        difficulty=AssessmentDifficulty.INTERMEDIATE,
        duration_minutes=45,
        status=status,
    )
    db.add(defn)
    db.flush()

    for idx in range(task_count):
        db.add(
            AssessmentTask(
                assessment_definition_id=defn.id,
                competency_id=competency.id,
                identifier=f"{identifier}_task_{idx}",
                order_index=idx + 1,
                title=f"Task {idx + 1}",
                task_type=TaskType.CODING,
                prompt="Implement solution",
                payload={"language": "python", "starter_code": "pass"},
            )
        )
    db.flush()
    return defn


def test_p1_assessment_catalog_list_bounded_query_count(db: Session) -> None:
    skill = Skill(
        canonical_name=f"Stage5Skill_{uuid.uuid4().hex[:6]}",
        category="Programming",
        aliases=[],
    )
    db.add(skill)
    db.flush()

    competency = Competency(
        skill_id=skill.id,
        identifier=f"comp_{uuid.uuid4().hex[:8]}",
        name="Problem Solving",
        description="Core problem solving",
        dimension=CompetencyDimension.PRACTICAL_IMPLEMENTATION,
        is_active=True,
    )
    db.add(competency)
    db.flush()

    uid = uuid.uuid4().hex[:8]
    # Seed 2 published assessments + 1 draft + 1 older superseded version
    _seed_published_assessment(
        db,
        identifier=f"assess_alpha_{uid}",
        title="Alpha Assessment",
        competency=competency,
        task_count=3,
        version=1,
        description_tag=uid,
    )
    _seed_published_assessment(
        db,
        identifier=f"assess_beta_{uid}",
        title="Beta Assessment",
        competency=competency,
        task_count=2,
        version=1,
        description_tag=uid,
    )
    _seed_published_assessment(
        db,
        identifier=f"assess_beta_{uid}",
        title="Beta Assessment v2",
        competency=competency,
        task_count=4,
        version=2,
        description_tag=uid,
    )
    _seed_published_assessment(
        db,
        identifier=f"assess_draft_{uid}",
        title="Draft Assessment",
        competency=competency,
        task_count=5,
        status=AssessmentStatus.DRAFT,
        description_tag=uid,
    )
    db.commit()

    service = AssessmentCatalogService(db)
    (items_2, total_2), queries_2 = _measure(
        db, lambda: service.list_published_assessments(search=uid, limit=20, offset=0)
    )
    assert total_2 == 2
    assert [(i.identifier, i.version, i.task_count) for i in items_2] == [
        (f"assess_alpha_{uid}", 1, 3),
        (f"assess_beta_{uid}", 2, 4),
    ]
    assert len(queries_2) == 2

    # Add 4 more published assessments with varying task counts
    for idx in range(4):
        _seed_published_assessment(
            db,
            identifier=f"assess_extra_{uid}_{idx}",
            title=f"Zeta Assessment {idx}",
            competency=competency,
            task_count=idx + 1,
            description_tag=uid,
        )
    db.commit()

    (items_6, total_6), queries_6 = _measure(
        db, lambda: service.list_published_assessments(search=uid, limit=20, offset=0)
    )
    assert total_6 == 6
    assert len(items_6) == 6
    assert len(queries_6) == len(queries_2) == 2
    assert [i.title for i in items_6] == sorted(i.title for i in items_6)


# =============================================================================
# P2: Candidate Skill Coverage Parity & Query-Count Scaling
# =============================================================================


def _create_coverage_user_and_graph(
    db: Session,
    *,
    skill_count: int,
) -> tuple[User, list[CandidateSkill], list[CandidateClaim]]:
    uid = uuid.uuid4().hex[:8]
    user = User(
        email=f"perf_cov_{uid}@nextround.in",
        name=f"Perf Cov {uid}",
        hashed_password="hashed_pw_test",
        is_active=True,
    )
    db.add(user)
    db.flush()

    avail_source = EvidenceSource(
        user_id=user.id,
        source_type=EvidenceSourceType.GITHUB_REPOSITORY,
        source_uri=f"https://github.com/perf-{uid}/repo",
        access_mode=AccessMode.PUBLIC,
        access_status=EvidenceSourceStatus.AVAILABLE,
    )
    revoked_source = EvidenceSource(
        user_id=user.id,
        source_type=EvidenceSourceType.GITHUB_REPOSITORY,
        source_uri=f"https://github.com/perf-{uid}/revoked",
        access_mode=AccessMode.AUTHORIZED,
        access_status=EvidenceSourceStatus.REVOKED,
    )
    db.add_all([avail_source, revoked_source])
    db.flush()

    created_skills: list[CandidateSkill] = []
    created_claims: list[CandidateClaim] = []
    now = datetime.now(UTC)

    for idx in range(skill_count):
        skill_name = f"PerfLang_{uid}_{idx}"
        skill = Skill(
            canonical_name=skill_name,
            category="Programming",
            aliases=[f"{skill_name}Alias"],
        )
        db.add(skill)
        db.flush()

        claim = CandidateClaim(
            user_id=user.id,
            claim_type=ClaimType.SKILL if idx % 2 == 0 else ClaimType.PROJECT,
            claim_text=(
                skill_name if idx % 2 == 0 else f"Built {skill_name} distributed worker"
            ),
            origin=ClaimOrigin.USER_DECLARED,
        )
        db.add(claim)
        db.flush()
        created_claims.append(claim)

        item = EvidenceItem(
            evidence_source_id=avail_source.id if idx % 3 != 0 else revoked_source.id,
            evidence_type=EvidenceType.REPOSITORY_METADATA,
            description=f"Implemented {skill_name} services",
            source_locator=f"src/service_{idx}.py",
            observed_data={
                "languages": [skill_name],
                "repository_name": f"{skill_name.lower()}-worker",
            },
            observed_at=now - timedelta(days=idx + 1),
        )
        db.add(item)
        db.flush()

        if idx % 2 == 0:
            db.add(
                VerificationResult(
                    candidate_claim_id=claim.id,
                    evidence_source_id=None,
                    verification_type=VerificationType.CLAIM_SUPPORT,
                    outcome=VerificationOutcome.SUPPORTED,
                    method_version="1.0",
                    explanation="Verified in test",
                    checked_at=now,
                )
            )
        else:
            db.add(
                VerificationResult(
                    candidate_claim_id=None,
                    evidence_source_id=avail_source.id,
                    verification_type=VerificationType.SOURCE_EXISTENCE,
                    outcome=VerificationOutcome.INCONCLUSIVE,
                    method_version="1.0",
                    explanation="Inconclusive check",
                    checked_at=now,
                )
            )

        cs = CandidateSkill(user_id=user.id, skill_id=skill.id)
        db.add(cs)
        db.flush()
        db.add_all(
            [
                CandidateSkillEvidence(
                    candidate_skill_id=cs.id,
                    candidate_claim_id=claim.id,
                ),
                CandidateSkillEvidence(
                    candidate_skill_id=cs.id,
                    evidence_item_id=item.id,
                ),
            ]
        )
        created_skills.append(cs)

    # Add an unassociated SKILL claim
    db.add(
        CandidateClaim(
            user_id=user.id,
            claim_type=ClaimType.SKILL,
            claim_text="Unlinked Rust",
            origin=ClaimOrigin.USER_DECLARED,
        )
    )
    db.commit()
    return user, created_skills, created_claims


def test_p2_coverage_parity_and_bounded_query_growth(db: Session) -> None:
    user_small, skills_small, claims_small = _create_coverage_user_and_graph(
        db, skill_count=2
    )
    user_large, skills_large, _claims_large = _create_coverage_user_and_graph(
        db, skill_count=8
    )

    coverage_service = CandidateSkillCoverageService(db)
    matching_service = ClaimEvidenceMatchingService(db)

    # Parity check: batched coverage report matches direct per-claim matching & individual lookup
    report_small, queries_small = _measure(
        db,
        lambda: coverage_service.get_coverage_report(
            user_small, freshness_threshold_days=30, limit=50, offset=0
        ),
    )
    assert report_small.total_skills_evaluated == len(skills_small)
    assert sum(report_small.status_summary.values()) == len(skills_small)
    assert report_small.unassociated_skill_claims_total == 1

    for skill_item in report_small.skills:
        individual = coverage_service.get_skill_coverage(
            user_small,
            skill_item.candidate_skill_id,
            freshness_threshold_days=30,
        )
        assert skill_item == individual

    for claim in claims_small:
        direct_match = matching_service.find_evidence_matches(user_small, claim.id)
        linked_claim_details = [
            c for sk in report_small.skills for c in sk.claims if c.claim_id == claim.id
        ]
        assert len(linked_claim_details) == 1
        assert (
            linked_claim_details[0].potential_matches_count
            == direct_match.total_matches
        )

    # Pagination preserves full-population status_summary
    paginated_report = coverage_service.get_coverage_report(
        user_large, limit=2, offset=1
    )
    assert paginated_report.total_skills_evaluated == len(skills_large)
    assert len(paginated_report.skills) == 2
    assert sum(paginated_report.status_summary.values()) == len(skills_large)

    # Query-count scaling: 8 skills with 8 claims & 8 evidence items uses the SAME query count as 2 skills
    report_large, queries_large = _measure(
        db,
        lambda: coverage_service.get_coverage_report(
            user_large, freshness_threshold_days=30, limit=50, offset=0
        ),
    )
    assert report_large.total_skills_evaluated == 8
    assert len(queries_large) == len(queries_small)


# =============================================================================
# P3: Study-Plan Preparation Batched Active-Topic Validation
# =============================================================================


def test_p3_batched_active_topic_validation(db: Session) -> None:
    uid = uuid.uuid4().hex[:8]
    subject = Subject(
        identifier=f"subj_{uid}",
        name="Systems",
        description="Systems subject",
        is_active=True,
    )
    db.add(subject)
    db.flush()

    active_topic_ids: list[uuid.UUID] = []
    for idx in range(10):
        topic = Topic(
            subject_id=subject.id,
            identifier=f"topic_{uid}_{idx}",
            name=f"Topic {idx}",
            description="Active topic",
            order_index=idx + 1,
            is_active=True,
        )
        db.add(topic)
        db.flush()
        active_topic_ids.append(topic.id)

    inactive_topic = Topic(
        subject_id=subject.id,
        identifier=f"topic_{uid}_inactive",
        name="Inactive Topic",
        description="Inactive",
        order_index=99,
        is_active=False,
    )
    db.add(inactive_topic)
    db.commit()

    study_plan_service = StudyPlanService(db)

    _, queries_1 = _measure(
        db, lambda: study_plan_service._validate_active_topics(active_topic_ids[:1])
    )
    _, queries_10 = _measure(
        db, lambda: study_plan_service._validate_active_topics(active_topic_ids)
    )
    assert len(queries_1) == 1
    assert len(queries_10) == 1

    with pytest.raises(StudyPlanTopicCatalogNotFoundError):
        study_plan_service._validate_active_topics(
            [*active_topic_ids, inactive_topic.id]
        )

    with pytest.raises(StudyPlanTopicCatalogNotFoundError):
        study_plan_service._validate_active_topics([*active_topic_ids, uuid.uuid4()])
