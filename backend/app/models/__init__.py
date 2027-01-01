from app.db.session import Base
from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.assessment_definition import (
    AssessmentDefinition,
    AssessmentDifficulty,
    AssessmentStatus,
    AssessmentType,
)
from app.models.assessment_task import AssessmentTask, TaskType
from app.models.candidate_claim import CandidateClaim, ClaimOrigin, ClaimType
from app.models.candidate_discipline import CandidateDiscipline
from app.models.candidate_profile import CandidateProfile
from app.models.candidate_skill import CandidateSkill, CandidateSkillEvidence
from app.models.candidate_target import CandidateTarget
from app.models.competency import Competency, CompetencyDimension
from app.models.evaluation import (
    CriterionDetermination,
    CriterionEvaluation,
    EvaluationRun,
    EvaluationRunStatus,
    ManualCriterionReview,
    ManualReview,
    ManualReviewStatus,
    ParticipationStatus,
    ReviewAssignmentStatus,
    TaskEvaluation,
)
from app.models.evaluation_rubric import EvaluationMode, EvaluationRubric
from app.models.evidence_item import EvidenceItem, EvidenceType
from app.models.evidence_source import (
    AccessMode,
    EvidenceSource,
    EvidenceSourceStatus,
    EvidenceSourceType,
)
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
from app.models.refresh_token import RefreshToken
from app.models.resume import Resume, ResumeStatus
from app.models.resume_parse import ParseStatus, ResumeParse
from app.models.role_requirement import (
    RequirementImportance,
    RequirementSourceType,
    RequirementType,
    RoleRequirement,
)
from app.models.skill import Skill
from app.models.study_plan import (
    PlannedActivity,
    PlannedActivityStatus,
    PlannedActivityType,
    StudyPlan,
    StudyPlanStatus,
    StudyPlanTopic,
    StudyPlanTopicStatus,
)
from app.models.task_submission import TaskSubmission, TaskSubmissionStatus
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
    VerificationEvidence,
    VerificationOutcome,
    VerificationResult,
    VerificationType,
)

__all__ = [
    "Base",
    "User",
    "RefreshToken",
    "Resume",
    "ResumeStatus",
    "ResumeParse",
    "ParseStatus",
    "CandidateProfile",
    "CandidateTarget",
    "CandidateClaim",
    "ClaimType",
    "ClaimOrigin",
    "EvidenceSource",
    "EvidenceSourceType",
    "AccessMode",
    "EvidenceSourceStatus",
    "EvidenceItem",
    "EvidenceType",
    "VerificationResult",
    "VerificationEvidence",
    "VerificationType",
    "VerificationOutcome",
    "Skill",
    "CandidateSkill",
    "CandidateSkillEvidence",
    "RoleRequirement",
    "RequirementType",
    "RequirementImportance",
    "RequirementSourceType",
    "Competency",
    "CompetencyDimension",
    "AssessmentDefinition",
    "AssessmentType",
    "AssessmentDifficulty",
    "AssessmentStatus",
    "AssessmentTask",
    "TaskType",
    "EvaluationRubric",
    "EvaluationMode",
    "AssessmentAttempt",
    "AttemptStatus",
    "TaskSubmission",
    "TaskSubmissionStatus",
    "EvaluationRun",
    "EvaluationRunStatus",
    "ParticipationStatus",
    "ReviewAssignmentStatus",
    "CriterionDetermination",
    "ManualReviewStatus",
    "TaskEvaluation",
    "CriterionEvaluation",
    "ManualReview",
    "ManualCriterionReview",
    "EngineeringDiscipline",
    "Subject",
    "DisciplineSubject",
    "Topic",
    "TopicPrerequisite",
    "PrerequisiteType",
    "TopicSkill",
    "LearningObjective",
    "CandidateDiscipline",
    "ContentStatus",
    "LearningDifficulty",
    "StudyMaterialType",
    "ExternalResourceType",
    "ExternalAccessType",
    "ResourceAvailabilityStatus",
    "StudyMaterial",
    "ExternalResource",
    "ExternalResourceTopic",
    "PracticeQuestionType",
    "PracticeSessionStatus",
    "PracticeAttemptStatus",
    "PracticeOutcome",
    "PracticeItem",
    "PracticeSession",
    "PracticeSessionItem",
    "PracticeAttempt",
    "PracticeEvaluation",
    "StudyPlanStatus",
    "StudyPlanTopicStatus",
    "PlannedActivityType",
    "PlannedActivityStatus",
    "StudyPlan",
    "StudyPlanTopic",
    "PlannedActivity",
]
