"""
Idempotent seed catalog for Phase 6.3 Hybrid Learning Content.
Seeds curated PUBLISHED StudyMaterials and ExternalResources across existing
Phase 6.2 Topics and LearningObjectives without creating or modifying taxonomy,
Skills, or Competencies, and without overwriting existing authored content.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TypedDict

from sqlalchemy import func, select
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
from app.models.taxonomy import LearningObjective, Subject, Topic
from app.services.learning_content_service import compute_study_material_hash
from app.utils.url_validator import normalize_and_validate_url


class SeedMaterialEntry(TypedDict):
    identifier: str
    subject_identifier: str
    topic_identifier: str
    objective_identifier: str | None
    material_type: StudyMaterialType
    title: str
    summary: str
    body_markdown: str
    difficulty: LearningDifficulty
    estimated_minutes: int
    order_index: int


class SeedExternalTopicLink(TypedDict):
    subject_identifier: str
    topic_identifier: str
    objective_identifier: str | None
    order_index: int


class SeedExternalResourceEntry(TypedDict):
    url: str
    title: str
    description: str
    provider: str
    resource_type: ExternalResourceType
    difficulty: LearningDifficulty
    access_type: ExternalAccessType
    availability_status: ResourceAvailabilityStatus
    topics: list[SeedExternalTopicLink]


@dataclass
class LearningContentSeedReport:
    """Summary of idempotent learning content seeding and any missing taxonomy references."""

    materials_created: int = 0
    external_resources_created: int = 0
    external_resource_links_created: int = 0
    missing_topics: list[str] = field(default_factory=list)
    missing_objectives: list[str] = field(default_factory=list)


SEED_MATERIALS: list[SeedMaterialEntry] = [
    {
        "identifier": "mat-py-gil-concurrency-guide",
        "subject_identifier": "programming-problem-solving",
        "topic_identifier": "python-concurrency-foundations",
        "objective_identifier": "lo-prog-py-memory-gil",
        "material_type": StudyMaterialType.EXPLANATION,
        "title": "Understanding Python's GIL and Concurrency Primitives",
        "summary": "Explains reference counting, the Global Interpreter Lock, threading vs multiprocessing, and asyncio event loops.",
        "body_markdown": (
            "# Python Memory & Concurrency Foundations\n\n"
            "CPython uses reference counting plus a cyclic garbage collector. "
            "The **Global Interpreter Lock (GIL)** ensures only one thread executes Python bytecode at a time.\n\n"
            "## Choosing the Right Primitive\n"
            "- **I/O-bound workloads**: Use `asyncio` or `threading` (I/O releases the GIL).\n"
            "- **CPU-bound workloads**: Use `multiprocessing` or native extensions.\n"
        ),
        "difficulty": LearningDifficulty.INTERMEDIATE,
        "estimated_minutes": 15,
        "order_index": 0,
    },
    {
        "identifier": "mat-dsa-trees-heaps-notes",
        "subject_identifier": "data-structures-algorithms",
        "topic_identifier": "trees-and-heaps",
        "objective_identifier": "lo-dsa-tree-traversals",
        "material_type": StudyMaterialType.REVISION_NOTE,
        "title": "Trees, BST Invariants, and Binary Heap Cheat Sheet",
        "summary": "Concise revision notes covering DFS/BFS traversals, BST properties, and O(log n) heap operations.",
        "body_markdown": (
            "# Trees & Binary Heaps\n\n"
            "- **In-order BST traversal** yields sorted keys in `O(n)`.\n"
            "- **Binary Heap**: `push` and `pop` run in `O(log n)`; bottom-up `heapify` runs in `O(n)`.\n"
        ),
        "difficulty": LearningDifficulty.BEGINNER,
        "estimated_minutes": 10,
        "order_index": 0,
    },
    {
        "identifier": "mat-sig-laplace-formula-sheet",
        "subject_identifier": "signals-and-systems",
        "topic_identifier": "laplace-z-transforms",
        "objective_identifier": "lo-sig-pole-zero-analysis",
        "material_type": StudyMaterialType.FORMULA_SHEET,
        "title": "Laplace & Z-Transform Pairs and Stability Criteria",
        "summary": "Key unilateral Laplace and Z-transform pairs, ROC properties, and BIBO stability conditions.",
        "body_markdown": (
            "# Laplace & Z-Transform Reference\n\n"
            "- **BIBO Stability (s-plane)**: All poles lie strictly in the left half-plane (`Re(s) < 0`).\n"
            "- **BIBO Stability (z-plane)**: All poles lie strictly inside the unit circle (`|z| < 1`).\n"
        ),
        "difficulty": LearningDifficulty.INTERMEDIATE,
        "estimated_minutes": 12,
        "order_index": 0,
    },
    {
        "identifier": "mat-thermo-carnot-worked-example",
        "subject_identifier": "thermodynamics",
        "topic_identifier": "first-second-laws-cycles",
        "objective_identifier": "lo-thermo-cycle-efficiency",
        "material_type": StudyMaterialType.WORKED_EXAMPLE,
        "title": "Worked Example: Carnot Cycle Thermal Efficiency",
        "summary": "Step-by-step derivation of thermal efficiency and net work output for an ideal Carnot heat engine.",
        "body_markdown": (
            "# Worked Example: Carnot Engine\n\n"
            "Given `T_H = 800 K` and `T_C = 300 K`:\n\n"
            "1. `eta_max = 1 - (T_C / T_H) = 1 - (300 / 800) = 0.625` (62.5%).\n"
            "2. For `Q_H = 1000 kJ`, net work `W_net = eta_max * Q_H = 625 kJ`.\n"
        ),
        "difficulty": LearningDifficulty.BEGINNER,
        "estimated_minutes": 10,
        "order_index": 0,
    },
    {
        "identifier": "mat-civil-beam-sfd-bmd-guide",
        "subject_identifier": "structural-analysis",
        "topic_identifier": "beams-shear-bending",
        "objective_identifier": "lo-civil-sfd-bmd",
        "material_type": StudyMaterialType.WORKED_EXAMPLE,
        "title": "Simply Supported Beam: Shear Force & Bending Moment",
        "summary": "Worked derivation of support reactions, shear force diagram, and maximum bending moment under UDL.",
        "body_markdown": (
            "# Simply Supported Beam with Uniformly Distributed Load\n\n"
            "For span `L` and load intensity `w`:\n\n"
            "- Support reactions: `R_A = R_B = wL / 2`.\n"
            "- Maximum bending moment at midspan (`x = L / 2`): `M_max = wL^2 / 8`.\n"
        ),
        "difficulty": LearningDifficulty.BEGINNER,
        "estimated_minutes": 15,
        "order_index": 0,
    },
]

SEED_EXTERNAL_RESOURCES: list[SeedExternalResourceEntry] = [
    {
        "url": "https://docs.python.org/3/library/asyncio.html",
        "title": "Python Official Documentation — asyncio",
        "description": "Authoritative reference for Python asynchronous I/O, event loops, tasks, and synchronization primitives.",
        "provider": "Python Software Foundation",
        "resource_type": ExternalResourceType.DOCUMENTATION,
        "difficulty": LearningDifficulty.INTERMEDIATE,
        "access_type": ExternalAccessType.FREE,
        "availability_status": ResourceAvailabilityStatus.AVAILABLE,
        "topics": [
            {
                "subject_identifier": "programming-problem-solving",
                "topic_identifier": "python-concurrency-foundations",
                "objective_identifier": "lo-prog-py-concurrency-debug",
                "order_index": 0,
            }
        ],
    },
    {
        "url": "https://ocw.mit.edu/courses/18-06-linear-algebra-spring-2010",
        "title": "MIT OCW 18.06 — Linear Algebra",
        "description": "Full university course covering vector spaces, eigenvalues, eigenvectors, and matrix decompositions.",
        "provider": "MIT OpenCourseWare",
        "resource_type": ExternalResourceType.COURSE,
        "difficulty": LearningDifficulty.INTERMEDIATE,
        "access_type": ExternalAccessType.FREE,
        "availability_status": ResourceAvailabilityStatus.AVAILABLE,
        "topics": [
            {
                "subject_identifier": "engineering-mathematics",
                "topic_identifier": "linear-algebra-eigenvalues",
                "objective_identifier": "lo-math-eigen-decomposition",
                "order_index": 0,
            }
        ],
    },
    {
        "url": "https://nptel.ac.in/courses/108104100",
        "title": "NPTEL — Signals and Systems",
        "description": "Structured engineering lectures on continuous/discrete-time LTI systems, Laplace, and Z-transforms.",
        "provider": "NPTEL",
        "resource_type": ExternalResourceType.VIDEO,
        "difficulty": LearningDifficulty.INTERMEDIATE,
        "access_type": ExternalAccessType.FREE,
        "availability_status": ResourceAvailabilityStatus.UNVERIFIED,
        "topics": [
            {
                "subject_identifier": "signals-and-systems",
                "topic_identifier": "laplace-z-transforms",
                "objective_identifier": "lo-sig-pole-zero-analysis",
                "order_index": 0,
            },
            {
                "subject_identifier": "control-systems",
                "topic_identifier": "bode-stability-analysis",
                "objective_identifier": None,
                "order_index": 1,
            },
        ],
    },
]


def seed_learning_content(db: Session) -> LearningContentSeedReport:
    """
    Idempotently seed curated Phase 6.3 StudyMaterials and ExternalResources.
    Resolves existing Topics and LearningObjectives by stable identifiers without
    creating taxonomy records or overwriting existing authored content.
    """
    report = LearningContentSeedReport()
    now = datetime.now(UTC)

    # Pre-load existing Topics keyed by (subject_identifier, topic_identifier)
    topic_rows = db.execute(
        select(Topic, Subject.identifier).join(Subject, Subject.id == Topic.subject_id)
    ).all()
    topic_map: dict[tuple[str, str], Topic] = {
        (subj_ident.strip().lower(), topic.identifier.strip().lower()): topic
        for topic, subj_ident in topic_rows
    }

    # Pre-load existing LearningObjectives keyed by identifier
    lo_map: dict[str, LearningObjective] = {
        lo.identifier.strip().lower(): lo
        for lo in db.execute(select(LearningObjective)).scalars().all()
    }

    # 1. Seed internal StudyMaterials (never overwrite existing identifier)
    for m_entry in SEED_MATERIALS:
        ident = m_entry["identifier"].strip().lower()
        existing_mat = (
            db.execute(
                select(StudyMaterial).where(
                    func.lower(StudyMaterial.identifier) == ident
                )
            )
            .scalars()
            .first()
        )
        if existing_mat is not None:
            continue

        topic_key = (
            m_entry["subject_identifier"].strip().lower(),
            m_entry["topic_identifier"].strip().lower(),
        )
        topic = topic_map.get(topic_key)
        if topic is None:
            label = f"{topic_key[0]}/{topic_key[1]}"
            if label not in report.missing_topics:
                report.missing_topics.append(label)
            continue

        lo_id = None
        obj_ident = m_entry["objective_identifier"]
        if obj_ident is not None:
            lo = lo_map.get(obj_ident.strip().lower())
            if lo is None:
                if obj_ident not in report.missing_objectives:
                    report.missing_objectives.append(obj_ident)
            elif lo.topic_id == topic.id:
                lo_id = lo.id

        content_hash = compute_study_material_hash(
            identifier=ident,
            material_type=m_entry["material_type"],
            title=m_entry["title"],
            summary=m_entry["summary"],
            body_markdown=m_entry["body_markdown"],
            difficulty=m_entry["difficulty"],
            estimated_minutes=m_entry["estimated_minutes"],
            content_metadata={},
        )
        db.add(
            StudyMaterial(
                topic_id=topic.id,
                learning_objective_id=lo_id,
                identifier=ident,
                version=1,
                status=ContentStatus.PUBLISHED,
                material_type=m_entry["material_type"],
                title=m_entry["title"],
                summary=m_entry["summary"],
                body_markdown=m_entry["body_markdown"],
                difficulty=m_entry["difficulty"],
                estimated_minutes=m_entry["estimated_minutes"],
                order_index=m_entry["order_index"],
                content_metadata={},
                content_hash=content_hash,
                published_at=now,
            )
        )
        db.flush()
        report.materials_created += 1

    # 2. Seed ExternalResources through normalize_and_validate_url
    for r_entry in SEED_EXTERNAL_RESOURCES:
        normalized_url = normalize_and_validate_url(r_entry["url"], source_type=None)
        existing_res = db.execute(
            select(ExternalResource).where(
                ExternalResource.normalized_url == normalized_url
            )
        ).scalar_one_or_none()
        if existing_res is not None:
            continue

        resolved_links: list[tuple[Topic, LearningObjective | None, int]] = []
        for link_entry in r_entry["topics"]:
            topic_key = (
                link_entry["subject_identifier"].strip().lower(),
                link_entry["topic_identifier"].strip().lower(),
            )
            topic = topic_map.get(topic_key)
            if topic is None:
                label = f"{topic_key[0]}/{topic_key[1]}"
                if label not in report.missing_topics:
                    report.missing_topics.append(label)
                continue

            lo_obj: LearningObjective | None = None
            obj_ident = link_entry["objective_identifier"]
            if obj_ident is not None:
                lo = lo_map.get(obj_ident.strip().lower())
                if lo is None:
                    if obj_ident not in report.missing_objectives:
                        report.missing_objectives.append(obj_ident)
                elif lo.topic_id == topic.id:
                    lo_obj = lo

            resolved_links.append((topic, lo_obj, link_entry["order_index"]))

        if not resolved_links:
            continue

        resource = ExternalResource(
            url=r_entry["url"].strip(),
            normalized_url=normalized_url,
            title=r_entry["title"],
            description=r_entry["description"],
            provider=r_entry["provider"],
            resource_type=r_entry["resource_type"],
            difficulty=r_entry["difficulty"],
            access_type=r_entry["access_type"],
            status=ContentStatus.PUBLISHED,
            availability_status=r_entry["availability_status"],
        )
        db.add(resource)
        db.flush()
        report.external_resources_created += 1

        for topic, lo_obj, order_idx in resolved_links:
            db.add(
                ExternalResourceTopic(
                    external_resource_id=resource.id,
                    topic_id=topic.id,
                    learning_objective_id=lo_obj.id if lo_obj is not None else None,
                    order_index=order_idx,
                )
            )
            report.external_resource_links_created += 1
        db.flush()

    db.commit()
    return report
