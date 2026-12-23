import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.assessment_definition import AssessmentDefinition
from app.models.candidate_claim import ClaimOrigin
from app.models.competency import CompetencyDimension
from app.models.resume_parse import ResumeParse
from app.models.role_requirement import (
    RequirementImportance,
    RequirementType,
    RoleRequirement,
)
from app.models.user import User
from app.models.verification_result import VerificationOutcome
from app.repositories.assessment_attempt import AssessmentAttemptRepository
from app.repositories.assessment_definition import AssessmentDefinitionRepository
from app.repositories.candidate_profile import CandidateProfileRepository
from app.repositories.candidate_target import CandidateTargetRepository
from app.repositories.resume import ResumeRepository
from app.repositories.resume_parse import ResumeParseRepository
from app.schemas.candidate_skill_coverage import (
    CandidateSkillCoverageItem,
    CandidateSkillCoverageReport,
    CandidateSkillCoverageStatus,
)
from app.schemas.recommendation import (
    CatalogCoverageStatus,
    CompletionCriteria,
    CompletionCriteriaType,
    GapCategory,
    RecommendationActionType,
    RecommendationItem,
    RecommendationPriorityTier,
    RecommendationProvenance,
    RecommendedAction,
    TargetRecommendationsReport,
)
from app.schemas.role_gap_analysis import (
    GapAnalysisStatus,
    RoleGapAnalysisReport,
    RoleGapRequirementItem,
)
from app.services.candidate_skill_coverage_service import (
    CandidateSkillCoverageService,
)
from app.services.role_gap_analysis_service import RoleGapAnalysisService

RECOMMENDATION_AUDIT_DISCLAIMERS: list[str] = [
    "Recommendations are deterministically derived from recorded role requirements, claims, and verified evidence.",
    "Task-scoped assessment outcomes establish competence only within the assessed task scope, not broad skill mastery.",
    "Missing, unverified, or inaccessible external sources do not imply lack of ability or candidate dishonesty.",
    "No aggregate readiness score or universal proficiency rating is calculated or implied.",
]

_IMPORTANCE_RANK: dict[RequirementImportance, int] = {
    RequirementImportance.REQUIRED: 0,
    RequirementImportance.PREFERRED: 1,
    RequirementImportance.UNSPECIFIED: 2,
}

_REQUIREMENT_TYPE_RANK: dict[RequirementType, int] = {
    RequirementType.QUALIFICATION: 0,
    RequirementType.SKILL: 1,
    RequirementType.EXPERIENCE: 2,
    RequirementType.OTHER: 3,
}

_IN_FLIGHT_ATTEMPT_STATUSES: frozenset[AttemptStatus] = frozenset(
    {
        AttemptStatus.INITIALIZED,
        AttemptStatus.IN_PROGRESS,
    }
)

_WAITING_ATTEMPT_STATUSES: frozenset[AttemptStatus] = frozenset(
    {
        AttemptStatus.SUBMITTED,
        AttemptStatus.EVALUATING,
        AttemptStatus.MANUAL_REVIEW_PENDING,
    }
)


class RecommendationService:
    """
    Deterministic, candidate-scoped, strictly read-only service that synthesizes
    explainable, prioritized recommendations from role-gap analysis, skill coverage,
    resume provenance, and published assessment catalog definitions.

    Invariants:
    1. Read-Only: Never mutates ORM entities, creates records, flushes, or commits.
    2. Candidate Isolation: Strictly scoped to authenticated user; unowned targets raise 404.
    3. Conservative Classification: Absent evidence never implies a knowledge/experience gap;
       unavailable sources never imply lack of ability or dishonesty.
    4. Task-Scoped Assessments: Assessment recommendations disclaim broad proficiency.
    5. Deterministic Prioritization: Lexicographic sort without numeric readiness scores.
    """

    def __init__(self, db: Session) -> None:
        self.db = db
        self.gap_service = RoleGapAnalysisService(db)
        self.coverage_service = CandidateSkillCoverageService(db)
        self.profile_repo = CandidateProfileRepository(db)
        self.target_repo = CandidateTargetRepository(db)
        self.resume_repo = ResumeRepository(db)
        self.parse_repo = ResumeParseRepository(db)
        self.definition_repo = AssessmentDefinitionRepository(db)
        self.attempt_repo = AssessmentAttemptRepository(db)

    def get_active_target_recommendations(
        self, user: User
    ) -> TargetRecommendationsReport | None:
        """
        Generate recommendations for the candidate's active target, or return None
        if the candidate has no profile or no active target.
        """
        profile = self.profile_repo.get_by_user_id(user.id)
        if not profile:
            return None
        active_target = self.target_repo.get_active_target(profile.id)
        if not active_target:
            return None
        return self.get_target_recommendations(user, active_target.id)

    def get_target_recommendations(
        self,
        user: User,
        target_id: uuid.UUID,
        *,
        gap_category: GapCategory | None = None,
        importance: RequirementImportance | None = None,
        include_resolved: bool = False,
        limit: int | None = None,
        offset: int = 0,
        gap_report: RoleGapAnalysisReport | None = None,
        coverage_report: CandidateSkillCoverageReport | None = None,
    ) -> TargetRecommendationsReport:
        """
        Generate a deterministic, read-only recommendations report for a specific
        candidate target. Raises 404 for nonexistent or unowned targets.

        `total_recommendations`, `category_summary`, `priority_summary`, and
        `importance_summary` always reflect the complete recommendation population
        for the target prior to filtering (`gap_category`, `importance`) and
        pagination (`limit`, `offset`).

        In Phase 5.2 (prior to Phase 5.3 resolution-state persistence), only active
        unresolved recommendations are synthesized; `include_resolved` is accepted
        for forward-compatible API contracts without fabricating resolved items.
        """
        # 1. Authoritative role-gap report (enforces candidate ownership -> 404)
        if gap_report is None:
            gap_report = self.gap_service.analyze_target_gaps(user, target_id)

        # 2. Authoritative full-population skill coverage report (1 batched pass)
        if coverage_report is None:
            coverage_report = self.coverage_service.get_coverage_report(
                user=user,
                skill_id=None,
                limit=10000,
                offset=0,
                unassociated_claims_limit=0,
                unassociated_claims_offset=0,
            )
        coverage_by_skill_id: dict[uuid.UUID, CandidateSkillCoverageItem] = {
            item.skill_id: item for item in coverage_report.skills
        }

        # 3. Requirement created_at timestamps for deterministic tie-breaking
        req_created_rows = self.db.execute(
            select(RoleRequirement.id, RoleRequirement.created_at).where(
                RoleRequirement.candidate_target_id == target_id
            )
        ).all()
        req_created_map: dict[uuid.UUID, datetime] = {
            row[0]: row[1] for row in req_created_rows
        }

        # 4. Latest resume & latest READY ResumeParse
        latest_resume_list = self.resume_repo.list_user_resumes(
            user.id, skip=0, limit=1
        )
        latest_resume = latest_resume_list[0] if latest_resume_list else None
        latest_ready_parse: ResumeParse | None = None
        latest_any_parse: ResumeParse | None = None
        if latest_resume is not None:
            latest_ready_parse = self.parse_repo.get_latest_successful_parse(
                latest_resume.id
            )
            all_parses = self.parse_repo.list_by_resume(latest_resume.id)
            if all_parses:
                latest_any_parse = all_parses[0]

        # 5. Batch-load PUBLISHED AssessmentDefinitions covering target skill_ids
        target_skill_ids = {
            req.skill_id for req in gap_report.requirements if req.skill_id is not None
        }
        published_defs = self.definition_repo.list_latest_published_for_skills(
            target_skill_ids
        )
        defs_by_skill: dict[uuid.UUID, list[AssessmentDefinition]] = {}
        matched_def_ids: set[uuid.UUID] = set()
        for defn in published_defs:
            matched_def_ids.add(defn.id)
            seen_skills_in_def: set[uuid.UUID] = set()
            for task in defn.tasks or []:
                comp = task.competency
                if (
                    comp is not None
                    and comp.is_active
                    and comp.skill_id in target_skill_ids
                    and comp.skill_id not in seen_skills_in_def
                ):
                    seen_skills_in_def.add(comp.skill_id)
                    defs_by_skill.setdefault(comp.skill_id, []).append(defn)

        # 6. Batch-load candidate's attempts for matched definitions
        attempts = self.attempt_repo.list_attempts_for_definitions(
            user.id, matched_def_ids
        )
        attempts_by_def: dict[uuid.UUID, list[AssessmentAttempt]] = {}
        for att in attempts:
            attempts_by_def.setdefault(att.assessment_definition_id, []).append(att)

        # 7. Synthesize per-requirement recommendations with deterministic sort keys
        ranked_items: list[
            tuple[tuple[int, int, int, datetime, str], RecommendationItem]
        ] = []

        for req_gap in gap_report.requirements:
            cov_item = (
                coverage_by_skill_id.get(req_gap.skill_id)
                if req_gap.skill_id is not None
                else None
            )
            rec = self._build_recommendation_for_requirement(
                req_gap=req_gap,
                cov_item=cov_item,
                has_resume=latest_resume is not None,
                latest_ready_parse=latest_ready_parse,
                latest_any_parse=latest_any_parse,
                candidate_defs=(
                    defs_by_skill.get(req_gap.skill_id, [])
                    if req_gap.skill_id is not None
                    else []
                ),
                attempts_by_def=attempts_by_def,
            )
            if rec is None:
                continue

            actionability_rank = self._actionability_rank(rec)
            req_created = req_created_map.get(
                req_gap.requirement_id, datetime.min.replace(tzinfo=UTC)
            )
            sort_key = (
                _IMPORTANCE_RANK[req_gap.importance],
                actionability_rank,
                _REQUIREMENT_TYPE_RANK[req_gap.requirement_type],
                req_created,
                str(req_gap.requirement_id),
            )
            ranked_items.append((sort_key, rec))

        ranked_items.sort(key=lambda pair: pair[0])
        all_recommendations = [pair[1] for pair in ranked_items]

        category_summary = {cat.value: 0 for cat in GapCategory}
        priority_summary = {tier.value: 0 for tier in RecommendationPriorityTier}
        importance_summary = {imp.value: 0 for imp in RequirementImportance}
        for rec in all_recommendations:
            category_summary[rec.gap_category.value] += 1
            priority_summary[rec.priority_tier.value] += 1
            importance_summary[rec.provenance.importance.value] += 1

        filtered_recommendations = self._filter_recommendations(
            all_recommendations,
            gap_category=gap_category,
            importance=importance,
            include_resolved=include_resolved,
        )
        paginated_recommendations = self._paginate_recommendations(
            filtered_recommendations,
            limit=limit,
            offset=offset,
        )

        return TargetRecommendationsReport(
            candidate_target_id=gap_report.candidate_target_id,
            role_title=gap_report.role_title,
            company=gap_report.company,
            generated_at=datetime.now(UTC),
            total_recommendations=len(all_recommendations),
            category_summary=category_summary,
            priority_summary=priority_summary,
            importance_summary=importance_summary,
            recommendations=paginated_recommendations,
            audit_disclaimers=list(RECOMMENDATION_AUDIT_DISCLAIMERS),
        )

    @staticmethod
    def _filter_recommendations(
        recommendations: list[RecommendationItem],
        *,
        gap_category: GapCategory | None,
        importance: RequirementImportance | None,
        include_resolved: bool,
    ) -> list[RecommendationItem]:
        """
        Filter sorted recommendations without altering their deterministic order.
        `include_resolved` is preserved for Phase 5.3 compatibility; Phase 5.2
        synthesizes active recommendations only.
        """
        _ = include_resolved
        result = recommendations
        if gap_category is not None:
            result = [r for r in result if r.gap_category == gap_category]
        if importance is not None:
            result = [r for r in result if r.provenance.importance == importance]
        return result

    @staticmethod
    def _paginate_recommendations(
        recommendations: list[RecommendationItem],
        *,
        limit: int | None,
        offset: int,
    ) -> list[RecommendationItem]:
        """Slice sorted/filtered recommendations using validated offset and optional limit."""
        if offset < 0:
            offset = 0
        if limit is None:
            return recommendations[offset:]
        return recommendations[offset : offset + limit]

    # -------------------------------------------------------------------------
    # Requirement-Level Classification & Action Synthesis
    # -------------------------------------------------------------------------

    def _build_recommendation_for_requirement(
        self,
        *,
        req_gap: RoleGapRequirementItem,
        cov_item: CandidateSkillCoverageItem | None,
        has_resume: bool,
        latest_ready_parse: ResumeParse | None,
        latest_any_parse: ResumeParse | None,
        candidate_defs: list[AssessmentDefinition],
        attempts_by_def: dict[uuid.UUID, list[AssessmentAttempt]],
    ) -> RecommendationItem | None:
        # 1. Unmapped requirement (skill_id is None)
        if req_gap.skill_id is None:
            return self._build_unmapped_recommendation(req_gap)

        # 2. Supported evidence -> check resume representation
        if req_gap.status == GapAnalysisStatus.SUPPORTED_EVIDENCE:
            return self._build_resume_gap_or_satisfied(
                req_gap=req_gap,
                cov_item=cov_item,
                has_resume=has_resume,
                latest_ready_parse=latest_ready_parse,
                latest_any_parse=latest_any_parse,
            )

        # 3. Non-supported gap -> classify conservatively
        gap_category = self._classify_non_supported_gap(req_gap, cov_item)
        action, criteria, selected_def_id, selected_attempt_id = (
            self._select_action_and_criteria(
                req_gap=req_gap,
                cov_item=cov_item,
                gap_category=gap_category,
                candidate_defs=candidate_defs,
                attempts_by_def=attempts_by_def,
            )
        )
        priority_tier = self._compute_priority_tier(
            importance=req_gap.importance,
            gap_category=gap_category,
            is_waiting_state=action.is_waiting_state,
        )

        skill_label = req_gap.canonical_skill_name or "target skill"
        title = self._build_title(gap_category, skill_label, action.action_type)
        explanation = self._build_explanation(req_gap, gap_category, action)

        provenance = self._build_provenance(
            req_gap=req_gap,
            cov_item=cov_item,
            latest_resume_parse_id=(
                latest_ready_parse.id if latest_ready_parse else None
            ),
            assessment_definition_id=selected_def_id,
            assessment_attempt_id=selected_attempt_id,
        )

        return RecommendationItem(
            recommendation_key=(
                f"{req_gap.requirement_id}:{gap_category.value}:{action.action_type.value}"
            ),
            gap_category=gap_category,
            priority_tier=priority_tier,
            title=title,
            explanation=explanation,
            action=action,
            completion_criteria=criteria,
            provenance=provenance,
        )

    def _build_unmapped_recommendation(
        self, req_gap: RoleGapRequirementItem
    ) -> RecommendationItem:
        action = RecommendedAction(
            action_type=RecommendationActionType.REVIEW_REQUIREMENT_MAPPING,
            instruction=(
                "Review this role requirement mapping or attach relevant supporting "
                "claims and evidence manually."
            ),
            rationale=(
                "This requirement is not mapped to a canonical skill in the catalog, "
                "so automated skill-evidence matching cannot evaluate it."
            ),
            catalog_coverage=CatalogCoverageStatus.NOT_APPLICABLE,
            is_waiting_state=False,
        )
        criteria = CompletionCriteria(
            criteria_type=CompletionCriteriaType.REQUIREMENT_MAPPED_TO_SKILL,
            description=(
                "Role requirement is mapped to a canonical skill or reviewed manually."
            ),
        )
        provenance = self._build_provenance(
            req_gap=req_gap,
            cov_item=None,
            latest_resume_parse_id=None,
            assessment_definition_id=None,
            assessment_attempt_id=None,
        )
        return RecommendationItem(
            recommendation_key=(
                f"{req_gap.requirement_id}:{GapCategory.UNMAPPED_REQUIREMENT.value}"
                f":{RecommendationActionType.REVIEW_REQUIREMENT_MAPPING.value}"
            ),
            gap_category=GapCategory.UNMAPPED_REQUIREMENT,
            priority_tier=RecommendationPriorityTier.LOW,
            title="Unmapped role requirement requires review",
            explanation=(
                f"Requirement '{req_gap.requirement_text}' is preserved as unmapped "
                "and could not be matched to a canonical skill automatically."
            ),
            action=action,
            completion_criteria=criteria,
            provenance=provenance,
        )

    def _build_resume_gap_or_satisfied(
        self,
        *,
        req_gap: RoleGapRequirementItem,
        cov_item: CandidateSkillCoverageItem | None,
        has_resume: bool,
        latest_ready_parse: ResumeParse | None,
        latest_any_parse: ResumeParse | None,
    ) -> RecommendationItem | None:
        skill_label = req_gap.canonical_skill_name or "this skill"

        # If resume is missing or latest parse is not READY, suppress definitive RESUME_GAP
        if not has_resume or latest_ready_parse is None:
            parse_note = (
                "No uploaded resume is on file."
                if not has_resume
                else (
                    f"Latest resume parse is currently '{latest_any_parse.status.value}'."
                    if latest_any_parse is not None
                    else "Latest resume has not been parsed yet."
                )
            )
            action = RecommendedAction(
                action_type=RecommendationActionType.AWAIT_RESUME_PARSE,
                instruction=(
                    "Upload a resume or wait for resume parsing to reach READY before "
                    "evaluating resume representation."
                ),
                rationale=(
                    f"Supporting evidence exists for {skill_label}, but resume "
                    f"representation cannot be verified yet. {parse_note}"
                ),
                catalog_coverage=CatalogCoverageStatus.NOT_APPLICABLE,
                is_waiting_state=True,
            )
            criteria = CompletionCriteria(
                criteria_type=CompletionCriteriaType.RESUME_PARSE_READY,
                description="A resume parse snapshot reaches READY status.",
                skill_id=req_gap.skill_id,
            )
            provenance = self._build_provenance(
                req_gap=req_gap,
                cov_item=cov_item,
                latest_resume_parse_id=(
                    latest_any_parse.id if latest_any_parse else None
                ),
                assessment_definition_id=None,
                assessment_attempt_id=None,
            )
            return RecommendationItem(
                recommendation_key=(
                    f"{req_gap.requirement_id}:{GapCategory.EVIDENCE_GAP.value}"
                    f":{RecommendationActionType.AWAIT_RESUME_PARSE.value}"
                ),
                gap_category=GapCategory.EVIDENCE_GAP,
                priority_tier=RecommendationPriorityTier.LOW,
                title=f"Resume representation pending parse for {skill_label}",
                explanation=(
                    f"Verified evidence supports {skill_label}, but resume representation "
                    f"cannot be checked until a READY resume parse is available. {parse_note}"
                ),
                action=action,
                completion_criteria=criteria,
                provenance=provenance,
            )

        # Check if any RESUME-origin claim from the latest READY parse is linked
        has_resume_claim = False
        if cov_item is not None:
            for claim in cov_item.claims:
                if (
                    claim.origin == ClaimOrigin.RESUME
                    and claim.provenance is not None
                    and claim.provenance.resume_parse_id == latest_ready_parse.id
                ):
                    has_resume_claim = True
                    break

        if has_resume_claim:
            return None

        action = RecommendedAction(
            action_type=RecommendationActionType.UPDATE_RESUME_COVERAGE,
            instruction=(
                f"Update your resume to reflect your verified work with {skill_label} "
                "and re-upload for parsing."
            ),
            rationale=(
                f"Verified evidence supports {skill_label}, but no claim from your "
                "latest READY resume parse references this skill."
            ),
            catalog_coverage=CatalogCoverageStatus.NOT_APPLICABLE,
            is_waiting_state=False,
        )
        criteria = CompletionCriteria(
            criteria_type=CompletionCriteriaType.RESUME_PARSE_CONTAINS_SKILL_CLAIM,
            description=(
                f"A newer READY resume parse includes a RESUME-origin claim linked to {skill_label}."
            ),
            skill_id=req_gap.skill_id,
        )
        priority_tier = self._compute_priority_tier(
            importance=req_gap.importance,
            gap_category=GapCategory.RESUME_GAP,
            is_waiting_state=False,
        )
        provenance = self._build_provenance(
            req_gap=req_gap,
            cov_item=cov_item,
            latest_resume_parse_id=latest_ready_parse.id,
            assessment_definition_id=None,
            assessment_attempt_id=None,
        )
        return RecommendationItem(
            recommendation_key=(
                f"{req_gap.requirement_id}:{GapCategory.RESUME_GAP.value}"
                f":{RecommendationActionType.UPDATE_RESUME_COVERAGE.value}"
            ),
            gap_category=GapCategory.RESUME_GAP,
            priority_tier=priority_tier,
            title=f"Highlight {skill_label} on your resume",
            explanation=(
                f"You have supporting evidence for {skill_label}, but your latest "
                "parsed resume does not include a corresponding claim."
            ),
            action=action,
            completion_criteria=criteria,
            provenance=provenance,
        )

    @staticmethod
    def _classify_non_supported_gap(
        req_gap: RoleGapRequirementItem,
        cov_item: CandidateSkillCoverageItem | None,
    ) -> GapCategory:
        is_contradicted = req_gap.status == GapAnalysisStatus.CONTRADICTED_VERIFICATION
        has_contradicted_assessment = cov_item is not None and (
            cov_item.coverage_status
            == CandidateSkillCoverageStatus.ASSESSMENT_CONTRADICTED
            or any(
                ao.latest_outcome == VerificationOutcome.CONTRADICTED
                for ao in cov_item.assessment_outcomes
            )
        )

        if req_gap.requirement_type == RequirementType.QUALIFICATION:
            if req_gap.importance == RequirementImportance.REQUIRED and is_contradicted:
                return GapCategory.ELIGIBILITY_GAP
            return GapCategory.EVIDENCE_GAP

        if req_gap.requirement_type == RequirementType.EXPERIENCE:
            if is_contradicted:
                return GapCategory.PRACTICAL_EXPERIENCE_GAP
            return GapCategory.EVIDENCE_GAP

        # SKILL or OTHER: require explicit contradicted evidence for KNOWLEDGE_GAP
        if is_contradicted or has_contradicted_assessment:
            return GapCategory.KNOWLEDGE_GAP
        return GapCategory.EVIDENCE_GAP

    def _select_action_and_criteria(
        self,
        *,
        req_gap: RoleGapRequirementItem,
        cov_item: CandidateSkillCoverageItem | None,
        gap_category: GapCategory,
        candidate_defs: list[AssessmentDefinition],
        attempts_by_def: dict[uuid.UUID, list[AssessmentAttempt]],
    ) -> tuple[
        RecommendedAction,
        CompletionCriteria,
        uuid.UUID | None,
        uuid.UUID | None,
    ]:
        skill_id = req_gap.skill_id
        skill_label = req_gap.canonical_skill_name or "target skill"

        # 1. Pending manual review / verification on existing assessment
        if req_gap.status == GapAnalysisStatus.ASSESSMENT_PENDING_VERIFICATION:
            # Check if an evaluation is still running/awaiting manual review
            matched_def, matched_attempt = self._match_catalog_and_attempt(
                req_type=req_gap.requirement_type,
                skill_id=skill_id,
                candidate_defs=candidate_defs,
                attempts_by_def=attempts_by_def,
            )
            if (
                matched_attempt is not None
                and matched_attempt.status in _WAITING_ATTEMPT_STATUSES
            ):
                return (
                    RecommendedAction(
                        action_type=RecommendationActionType.AWAIT_EVALUATION,
                        instruction=(
                            f"Wait for evaluation and review of your submitted assessment "
                            f"for {skill_label} to complete."
                        ),
                        rationale=(
                            "An assessment submission is currently awaiting evaluation "
                            "or manual review."
                        ),
                        catalog_coverage=CatalogCoverageStatus.AWAITING_EVALUATION_RESULT,
                        is_waiting_state=True,
                        assessment_definition_id=(
                            matched_def.id if matched_def else None
                        ),
                        assessment_identifier=(
                            matched_def.identifier if matched_def else None
                        ),
                        assessment_title=matched_def.title if matched_def else None,
                        assessment_attempt_id=matched_attempt.id,
                    ),
                    CompletionCriteria(
                        criteria_type=CompletionCriteriaType.EVALUATION_COMPLETED,
                        description=(
                            "In-flight assessment evaluation completes and updates verification status."
                        ),
                        skill_id=skill_id,
                        assessment_definition_id=(
                            matched_def.id if matched_def else None
                        ),
                    ),
                    matched_def.id if matched_def else None,
                    matched_attempt.id,
                )

        # 2. Unavailable external source(s)
        if req_gap.status == GapAnalysisStatus.UNAVAILABLE_EVIDENCE:
            unavailable_source_ids: list[uuid.UUID] = []
            if cov_item is not None:
                unavailable_source_ids = list(
                    dict.fromkeys(
                        item.evidence_source_id
                        for item in cov_item.historical_unavailable_evidence
                    )
                )
            if not unavailable_source_ids:
                unavailable_source_ids = list(
                    req_gap.supporting_records.evidence_source_ids
                )
            return (
                RecommendedAction(
                    action_type=RecommendationActionType.CONNECT_OR_REFRESH_SOURCE,
                    instruction=(
                        f"Restore access to or reconnect your evidence source(s) for "
                        f"{skill_label} so verification checks can run."
                    ),
                    rationale=(
                        "Existing evidence sources are currently unavailable, revoked, "
                        "errored, or unchecked. This is an access limitation, not a "
                        "negative capability finding."
                    ),
                    catalog_coverage=CatalogCoverageStatus.NOT_APPLICABLE,
                    is_waiting_state=False,
                    evidence_source_ids=unavailable_source_ids,
                ),
                CompletionCriteria(
                    criteria_type=CompletionCriteriaType.SOURCE_AVAILABLE_AND_VERIFIED,
                    description=(
                        "Evidence source becomes AVAILABLE and a subsequent verification check evaluates the evidence."
                    ),
                    skill_id=skill_id,
                    evidence_source_ids=unavailable_source_ids,
                    required_verification_outcome=VerificationOutcome.SUPPORTED,
                ),
                None,
                None,
            )

        # 3. Existing potential evidence matches or unverified claims (only when not contradicted)
        if (
            cov_item is not None
            and cov_item.potential_evidence_matches
            and gap_category == GapCategory.EVIDENCE_GAP
            and req_gap.status
            in (
                GapAnalysisStatus.MISSING_RECORDED_COVERAGE,
                GapAnalysisStatus.EVIDENCE_GAP,
                GapAnalysisStatus.UNVERIFIED_EVIDENCE,
            )
        ):
            match_item_ids = [
                m.evidence_item_id for m in cov_item.potential_evidence_matches
            ]
            claim_ids = list(req_gap.supporting_records.candidate_claim_ids)
            return (
                RecommendedAction(
                    action_type=RecommendationActionType.LINK_OR_VERIFY_EXISTING_EVIDENCE,
                    instruction=(
                        f"Link and verify your existing repository evidence matching "
                        f"{skill_label}."
                    ),
                    rationale=(
                        "Potential repository evidence matches were detected for your "
                        "recorded claims, but have not yet been linked and verified."
                    ),
                    catalog_coverage=CatalogCoverageStatus.NOT_APPLICABLE,
                    is_waiting_state=False,
                    claim_ids=claim_ids,
                    potential_match_item_ids=match_item_ids,
                ),
                CompletionCriteria(
                    criteria_type=CompletionCriteriaType.CLAIM_VERIFIED_SUPPORTED,
                    description=(
                        f"Matched evidence is linked to {skill_label} and verified as SUPPORTED."
                    ),
                    skill_id=skill_id,
                    claim_ids=claim_ids,
                    required_verification_outcome=VerificationOutcome.SUPPORTED,
                ),
                None,
                None,
            )

        # 4. Published assessment catalog matching by competency dimension
        matched_def, matched_attempt = self._match_catalog_and_attempt(
            req_type=req_gap.requirement_type,
            skill_id=skill_id,
            candidate_defs=candidate_defs,
            attempts_by_def=attempts_by_def,
        )
        if matched_def is not None and skill_id is not None:
            matched_dims = self._extract_matching_dimensions(matched_def, skill_id)
            if (
                matched_attempt is not None
                and matched_attempt.status in _WAITING_ATTEMPT_STATUSES
            ):
                return (
                    RecommendedAction(
                        action_type=RecommendationActionType.AWAIT_EVALUATION,
                        instruction=(
                            f"Wait for your submitted attempt on '{matched_def.title}' "
                            "to finish evaluation."
                        ),
                        rationale=(
                            "You already have an assessment submission awaiting evaluation "
                            f"for {skill_label}."
                        ),
                        catalog_coverage=CatalogCoverageStatus.AWAITING_EVALUATION_RESULT,
                        is_waiting_state=True,
                        assessment_definition_id=matched_def.id,
                        assessment_identifier=matched_def.identifier,
                        assessment_title=matched_def.title,
                        assessment_attempt_id=matched_attempt.id,
                        matched_competency_dimensions=matched_dims,
                    ),
                    CompletionCriteria(
                        criteria_type=CompletionCriteriaType.EVALUATION_COMPLETED,
                        description=(
                            f"Evaluation for '{matched_def.title}' completes and projects verification results."
                        ),
                        skill_id=skill_id,
                        assessment_definition_id=matched_def.id,
                    ),
                    matched_def.id,
                    matched_attempt.id,
                )

            if (
                matched_attempt is not None
                and matched_attempt.status in _IN_FLIGHT_ATTEMPT_STATUSES
            ):
                return (
                    RecommendedAction(
                        action_type=RecommendationActionType.RESUME_IN_PROGRESS_ASSESSMENT,
                        instruction=(
                            f"Resume and submit your in-progress attempt on '{matched_def.title}' "
                            f"for {skill_label}."
                        ),
                        rationale=(
                            "You already have an active attempt on a published assessment "
                            f"covering {skill_label}. Completing it provides task-scoped "
                            "evidence without establishing broad skill proficiency."
                        ),
                        catalog_coverage=CatalogCoverageStatus.IN_PROGRESS_ATTEMPT_EXISTS,
                        is_waiting_state=False,
                        assessment_definition_id=matched_def.id,
                        assessment_identifier=matched_def.identifier,
                        assessment_title=matched_def.title,
                        assessment_attempt_id=matched_attempt.id,
                        matched_competency_dimensions=matched_dims,
                    ),
                    CompletionCriteria(
                        criteria_type=CompletionCriteriaType.ASSESSMENT_EVALUATED_SUPPORTED,
                        description=(
                            f"Attempt on '{matched_def.title}' reaches EVALUATED with SUPPORTED "
                            f"task verification for {skill_label}."
                        ),
                        skill_id=skill_id,
                        assessment_definition_id=matched_def.id,
                        required_verification_outcome=VerificationOutcome.SUPPORTED,
                    ),
                    matched_def.id,
                    matched_attempt.id,
                )

            return (
                RecommendedAction(
                    action_type=RecommendationActionType.COMPLETE_ASSESSMENT,
                    instruction=(
                        f"Complete the published assessment '{matched_def.title}' to "
                        f"demonstrate task-scoped capability in {skill_label}."
                    ),
                    rationale=(
                        f"A published assessment covering {skill_label} is available. "
                        "Task-scoped assessment results establish competence within the "
                        "assessed task scope, not broad skill mastery."
                    ),
                    catalog_coverage=CatalogCoverageStatus.PUBLISHED_ASSESSMENT_AVAILABLE,
                    is_waiting_state=False,
                    assessment_definition_id=matched_def.id,
                    assessment_identifier=matched_def.identifier,
                    assessment_title=matched_def.title,
                    matched_competency_dimensions=matched_dims,
                ),
                CompletionCriteria(
                    criteria_type=CompletionCriteriaType.ASSESSMENT_EVALUATED_SUPPORTED,
                    description=(
                        f"An attempt on '{matched_def.title}' reaches EVALUATED and projects a "
                        f"SUPPORTED verification outcome for {skill_label}."
                    ),
                    skill_id=skill_id,
                    assessment_definition_id=matched_def.id,
                    required_verification_outcome=VerificationOutcome.SUPPORTED,
                ),
                matched_def.id,
                None,
            )

        # 5. No suitable published assessment in catalog -> fallback evidence/project action
        if req_gap.requirement_type == RequirementType.QUALIFICATION:
            return (
                RecommendedAction(
                    action_type=RecommendationActionType.UPLOAD_QUALIFICATION_PROOF,
                    instruction=(
                        f"Provide verifiable qualification or certification documentation "
                        f"for {skill_label}."
                    ),
                    rationale=(
                        "No suitable published assessment exists in the catalog for this "
                        "qualification requirement."
                    ),
                    catalog_coverage=CatalogCoverageStatus.NO_SUITABLE_PUBLISHED_ASSESSMENT,
                    is_waiting_state=False,
                ),
                CompletionCriteria(
                    criteria_type=CompletionCriteriaType.QUALIFICATION_VERIFIED_SUPPORTED,
                    description=(
                        f"Qualification evidence for {skill_label} is recorded and verified as SUPPORTED."
                    ),
                    skill_id=skill_id,
                    required_verification_outcome=VerificationOutcome.SUPPORTED,
                ),
                None,
                None,
            )

        if req_gap.requirement_type == RequirementType.EXPERIENCE:
            return (
                RecommendedAction(
                    action_type=RecommendationActionType.DOCUMENT_IMPLEMENTATION,
                    instruction=(
                        f"Connect a repository or document a real implementation demonstrating "
                        f"practical experience with {skill_label}."
                    ),
                    rationale=(
                        "No suitable published assessment exists in the catalog for this "
                        "experience requirement; verifiable project evidence is recommended."
                    ),
                    catalog_coverage=CatalogCoverageStatus.NO_SUITABLE_PUBLISHED_ASSESSMENT,
                    is_waiting_state=False,
                ),
                CompletionCriteria(
                    criteria_type=CompletionCriteriaType.PROJECT_EVIDENCE_RECORDED,
                    description=(
                        f"Verifiable implementation evidence for {skill_label} is collected from an "
                        "AVAILABLE source and associated with the skill."
                    ),
                    skill_id=skill_id,
                    required_verification_outcome=VerificationOutcome.SUPPORTED,
                ),
                None,
                None,
            )

        return (
            RecommendedAction(
                action_type=RecommendationActionType.ADD_PROJECT_EVIDENCE,
                instruction=(
                    f"Connect an accessible GitHub repository or add verifiable project "
                    f"evidence demonstrating {skill_label}."
                ),
                rationale=(
                    "No suitable published assessment exists in the catalog for "
                    f"{skill_label}; collecting verifiable project evidence is the "
                    "recommended next step."
                ),
                catalog_coverage=CatalogCoverageStatus.NO_SUITABLE_PUBLISHED_ASSESSMENT,
                is_waiting_state=False,
            ),
            CompletionCriteria(
                criteria_type=CompletionCriteriaType.PROJECT_EVIDENCE_RECORDED,
                description=(
                    f"Evidence items for {skill_label} are collected from an AVAILABLE source "
                    "and linked to your skill profile."
                ),
                skill_id=skill_id,
                required_verification_outcome=VerificationOutcome.SUPPORTED,
            ),
            None,
            None,
        )

    # -------------------------------------------------------------------------
    # Catalog Matching & Ranking Helpers
    # -------------------------------------------------------------------------

    def _match_catalog_and_attempt(
        self,
        *,
        req_type: RequirementType,
        skill_id: uuid.UUID | None,
        candidate_defs: list[AssessmentDefinition],
        attempts_by_def: dict[uuid.UUID, list[AssessmentAttempt]],
    ) -> tuple[AssessmentDefinition | None, AssessmentAttempt | None]:
        if skill_id is None or not candidate_defs:
            return None, None

        resolved_skill_id: uuid.UUID = skill_id

        def _rank_def(defn: AssessmentDefinition) -> tuple[int, str, int, str]:
            dims = set(self._extract_matching_dimensions(defn, resolved_skill_id))
            if req_type == RequirementType.EXPERIENCE:
                if CompetencyDimension.PRACTICAL_IMPLEMENTATION in dims:
                    dim_rank = 0
                elif (
                    CompetencyDimension.DEBUGGING_CODE_COMPREHENSION in dims
                    or CompetencyDimension.SYSTEM_DESIGN_TRADEOFFS in dims
                ):
                    dim_rank = 1
                else:
                    dim_rank = 2
            else:
                if (
                    CompetencyDimension.KNOWLEDGE in dims
                    or CompetencyDimension.DEBUGGING_CODE_COMPREHENSION in dims
                ):
                    dim_rank = 0
                elif CompetencyDimension.PRACTICAL_IMPLEMENTATION in dims:
                    dim_rank = 1
                else:
                    dim_rank = 2
            return (dim_rank, defn.identifier, -defn.version, str(defn.id))

        sorted_defs = sorted(candidate_defs, key=_rank_def)
        for defn in sorted_defs:
            att_list = attempts_by_def.get(defn.id, [])
            for att in att_list:
                if (
                    att.status
                    in _WAITING_ATTEMPT_STATUSES | _IN_FLIGHT_ATTEMPT_STATUSES
                ):
                    return defn, att
        return sorted_defs[0], None

    @staticmethod
    def _extract_matching_dimensions(
        defn: AssessmentDefinition, skill_id: uuid.UUID
    ) -> list[CompetencyDimension]:
        dims: list[CompetencyDimension] = []
        seen: set[CompetencyDimension] = set()
        for task in defn.tasks or []:
            comp = task.competency
            if (
                comp is not None
                and comp.is_active
                and comp.skill_id == skill_id
                and comp.dimension not in seen
            ):
                seen.add(comp.dimension)
                dims.append(comp.dimension)
        return dims

    @staticmethod
    def _actionability_rank(rec: RecommendationItem) -> int:
        if rec.gap_category == GapCategory.UNMAPPED_REQUIREMENT:
            return 3
        if rec.action.is_waiting_state:
            return 3
        if rec.gap_category in (
            GapCategory.ELIGIBILITY_GAP,
            GapCategory.KNOWLEDGE_GAP,
            GapCategory.PRACTICAL_EXPERIENCE_GAP,
        ):
            return 0
        if rec.gap_category == GapCategory.EVIDENCE_GAP:
            return 1
        return 2  # RESUME_GAP

    @staticmethod
    def _compute_priority_tier(
        *,
        importance: RequirementImportance,
        gap_category: GapCategory,
        is_waiting_state: bool,
    ) -> RecommendationPriorityTier:
        if is_waiting_state or gap_category == GapCategory.UNMAPPED_REQUIREMENT:
            return RecommendationPriorityTier.LOW
        if importance == RequirementImportance.REQUIRED:
            if gap_category == GapCategory.RESUME_GAP:
                return RecommendationPriorityTier.MEDIUM
            return RecommendationPriorityTier.HIGH
        if importance == RequirementImportance.PREFERRED:
            if gap_category == GapCategory.RESUME_GAP:
                return RecommendationPriorityTier.LOW
            return RecommendationPriorityTier.MEDIUM
        return RecommendationPriorityTier.LOW

    @staticmethod
    def _build_title(
        gap_category: GapCategory,
        skill_label: str,
        action_type: RecommendationActionType,
    ) -> str:
        if action_type == RecommendationActionType.AWAIT_EVALUATION:
            return f"Evaluation in progress for {skill_label}"
        if action_type == RecommendationActionType.RESUME_IN_PROGRESS_ASSESSMENT:
            return f"Resume assessment for {skill_label}"
        if gap_category == GapCategory.KNOWLEDGE_GAP:
            return f"Address knowledge gap in {skill_label}"
        if gap_category == GapCategory.ELIGIBILITY_GAP:
            return f"Address mandatory qualification for {skill_label}"
        if gap_category == GapCategory.PRACTICAL_EXPERIENCE_GAP:
            return f"Address practical experience gap in {skill_label}"
        if gap_category == GapCategory.RESUME_GAP:
            return f"Highlight {skill_label} on your resume"
        return f"Strengthen verifiable evidence for {skill_label}"

    @staticmethod
    def _build_explanation(
        req_gap: RoleGapRequirementItem,
        gap_category: GapCategory,
        action: RecommendedAction,
    ) -> str:
        if action.action_type == RecommendationActionType.AWAIT_EVALUATION:
            return (
                f"Your submission for '{req_gap.requirement_text}' is currently awaiting "
                "evaluation or manual review."
            )
        if gap_category == GapCategory.KNOWLEDGE_GAP:
            return (
                f"Evaluation results for '{req_gap.requirement_text}' indicate unmet "
                "criteria within the assessed task scope."
            )
        if gap_category == GapCategory.ELIGIBILITY_GAP:
            return (
                f"Mandatory qualification requirement '{req_gap.requirement_text}' "
                "has contradicting verification evidence and requires valid proof."
            )
        if gap_category == GapCategory.PRACTICAL_EXPERIENCE_GAP:
            return (
                f"Verification evidence for experience requirement '{req_gap.requirement_text}' "
                "indicated unmet criteria; updated implementation evidence is recommended."
            )
        if req_gap.status == GapAnalysisStatus.UNAVAILABLE_EVIDENCE:
            return (
                f"Linked evidence for '{req_gap.requirement_text}' is currently unavailable "
                "due to source access limitations, not a negative capability finding."
            )
        return (
            f"Current available evidence does not yet establish '{req_gap.requirement_text}'. "
            "Adding or verifying supporting evidence will clarify coverage."
        )

    @staticmethod
    def _build_provenance(
        *,
        req_gap: RoleGapRequirementItem,
        cov_item: CandidateSkillCoverageItem | None,
        latest_resume_parse_id: uuid.UUID | None,
        assessment_definition_id: uuid.UUID | None,
        assessment_attempt_id: uuid.UUID | None,
    ) -> RecommendationProvenance:
        return RecommendationProvenance(
            requirement_id=req_gap.requirement_id,
            requirement_text=req_gap.requirement_text,
            requirement_type=req_gap.requirement_type,
            importance=req_gap.importance,
            skill_id=req_gap.skill_id,
            canonical_skill_name=req_gap.canonical_skill_name,
            gap_status=req_gap.status,
            coverage_status=cov_item.coverage_status if cov_item else None,
            candidate_skill_id=req_gap.supporting_records.candidate_skill_id,
            candidate_claim_ids=list(req_gap.supporting_records.candidate_claim_ids),
            evidence_item_ids=list(req_gap.supporting_records.evidence_item_ids),
            evidence_source_ids=list(req_gap.supporting_records.evidence_source_ids),
            verification_result_ids=list(
                req_gap.supporting_records.verification_result_ids
            ),
            latest_resume_parse_id=latest_resume_parse_id,
            assessment_definition_id=assessment_definition_id,
            assessment_attempt_id=assessment_attempt_id,
        )
