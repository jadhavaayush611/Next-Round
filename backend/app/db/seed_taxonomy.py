"""
Idempotent seed catalog for Phase 6.2 Multi-Discipline Taxonomy.
Seeds the five core engineering disciplines, shared and discipline-specific subjects,
representative topics, acyclic prerequisites, and mappings to existing Skills and Competencies.

Never creates new Skill or Competency records; missing catalog references remain
unmapped and are reported in TaxonomySeedReport.
"""

from dataclasses import dataclass, field
from typing import TypedDict

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.competency import Competency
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
from app.services.taxonomy_service import TaxonomyService


class SeedDisciplineEntry(TypedDict):
    identifier: str
    name: str
    description: str


class SeedDisciplineLink(TypedDict):
    discipline_identifier: str
    order_index: int
    is_core: bool


class SeedSubjectEntry(TypedDict):
    identifier: str
    name: str
    description: str
    disciplines: list[SeedDisciplineLink]


class SeedObjectiveEntry(TypedDict):
    identifier: str
    title: str
    description: str
    competency_identifier: str | None


class SeedTopicEntry(TypedDict):
    subject_identifier: str
    identifier: str
    name: str
    description: str
    order_index: int
    skill_names: list[str]
    objectives: list[SeedObjectiveEntry]


class SeedPrerequisiteEntry(TypedDict):
    topic_subject: str
    topic_identifier: str
    prereq_subject: str
    prereq_identifier: str
    relationship_type: PrerequisiteType


@dataclass
class TaxonomySeedReport:
    """Summary of idempotent taxonomy seeding and any unmapped external catalog references."""

    disciplines_created: int = 0
    subjects_created: int = 0
    discipline_subject_links_created: int = 0
    topics_created: int = 0
    prerequisites_created: int = 0
    topic_skills_created: int = 0
    objectives_created: int = 0
    missing_skills: list[str] = field(default_factory=list)
    missing_competencies: list[str] = field(default_factory=list)


SEED_DISCIPLINES: list[SeedDisciplineEntry] = [
    {
        "identifier": "computer-science",
        "name": "Computer Science",
        "description": "Computing theory, algorithms, software systems, databases, and distributed architecture.",
    },
    {
        "identifier": "electronics-communication",
        "name": "Electronics and Communication",
        "description": "Analog and digital electronics, signal processing, communication systems, and embedded hardware.",
    },
    {
        "identifier": "electrical-engineering",
        "name": "Electrical Engineering",
        "description": "Circuit theory, power systems, electrical machines, and control engineering.",
    },
    {
        "identifier": "mechanical-engineering",
        "name": "Mechanical Engineering",
        "description": "Thermodynamics, fluid mechanics, solid mechanics, machine design, and manufacturing.",
    },
    {
        "identifier": "civil-engineering",
        "name": "Civil Engineering",
        "description": "Structural analysis, geotechnical engineering, transportation, and construction materials.",
    },
]

SEED_SUBJECTS: list[SeedSubjectEntry] = [
    {
        "identifier": "engineering-mathematics",
        "name": "Engineering Mathematics",
        "description": "Linear algebra, calculus, differential equations, and probability foundations for engineering.",
        "disciplines": [
            {
                "discipline_identifier": "computer-science",
                "order_index": 0,
                "is_core": True,
            },
            {
                "discipline_identifier": "electronics-communication",
                "order_index": 0,
                "is_core": True,
            },
            {
                "discipline_identifier": "electrical-engineering",
                "order_index": 0,
                "is_core": True,
            },
            {
                "discipline_identifier": "mechanical-engineering",
                "order_index": 0,
                "is_core": True,
            },
            {
                "discipline_identifier": "civil-engineering",
                "order_index": 0,
                "is_core": True,
            },
        ],
    },
    {
        "identifier": "programming-problem-solving",
        "name": "Programming and Problem Solving",
        "description": "Structured programming, data representation, and computational problem solving.",
        "disciplines": [
            {
                "discipline_identifier": "computer-science",
                "order_index": 1,
                "is_core": True,
            },
            {
                "discipline_identifier": "electronics-communication",
                "order_index": 1,
                "is_core": True,
            },
            {
                "discipline_identifier": "electrical-engineering",
                "order_index": 1,
                "is_core": False,
            },
            {
                "discipline_identifier": "mechanical-engineering",
                "order_index": 1,
                "is_core": False,
            },
        ],
    },
    {
        "identifier": "digital-logic",
        "name": "Digital Logic Design",
        "description": "Boolean algebra, combinational and sequential circuits, and finite state machines.",
        "disciplines": [
            {
                "discipline_identifier": "computer-science",
                "order_index": 2,
                "is_core": True,
            },
            {
                "discipline_identifier": "electronics-communication",
                "order_index": 2,
                "is_core": True,
            },
            {
                "discipline_identifier": "electrical-engineering",
                "order_index": 2,
                "is_core": True,
            },
        ],
    },
    {
        "identifier": "data-structures-algorithms",
        "name": "Data Structures and Algorithms",
        "description": "Core data structures, algorithmic paradigms, complexity analysis, and graph algorithms.",
        "disciplines": [
            {
                "discipline_identifier": "computer-science",
                "order_index": 3,
                "is_core": True,
            },
        ],
    },
    {
        "identifier": "signals-and-systems",
        "name": "Signals and Systems",
        "description": "Continuous and discrete-time signals, LTI systems, Fourier, Laplace, and Z-transforms.",
        "disciplines": [
            {
                "discipline_identifier": "electronics-communication",
                "order_index": 3,
                "is_core": True,
            },
            {
                "discipline_identifier": "electrical-engineering",
                "order_index": 3,
                "is_core": True,
            },
        ],
    },
    {
        "identifier": "control-systems",
        "name": "Control Systems",
        "description": "Feedback control, transfer functions, stability criteria, and frequency-domain design.",
        "disciplines": [
            {
                "discipline_identifier": "electronics-communication",
                "order_index": 4,
                "is_core": False,
            },
            {
                "discipline_identifier": "electrical-engineering",
                "order_index": 4,
                "is_core": True,
            },
            {
                "discipline_identifier": "mechanical-engineering",
                "order_index": 2,
                "is_core": True,
            },
        ],
    },
    {
        "identifier": "thermodynamics",
        "name": "Engineering Thermodynamics",
        "description": "Laws of thermodynamics, entropy, thermodynamic cycles, and heat transfer fundamentals.",
        "disciplines": [
            {
                "discipline_identifier": "mechanical-engineering",
                "order_index": 3,
                "is_core": True,
            },
        ],
    },
    {
        "identifier": "structural-analysis",
        "name": "Structural Analysis",
        "description": "Statics, determinate and indeterminate beams, trusses, and shear/bending moment analysis.",
        "disciplines": [
            {
                "discipline_identifier": "civil-engineering",
                "order_index": 1,
                "is_core": True,
            },
        ],
    },
]

SEED_TOPICS: list[SeedTopicEntry] = [
    {
        "subject_identifier": "engineering-mathematics",
        "identifier": "linear-algebra-eigenvalues",
        "name": "Linear Algebra and Eigenvalues",
        "description": "Matrix operations, vector spaces, rank, eigenvalues, and eigenvectors.",
        "order_index": 0,
        "skill_names": ["Python"],
        "objectives": [
            {
                "identifier": "lo-math-eigen-decomposition",
                "title": "Compute Eigenvalues and Eigenvectors",
                "description": "Solve characteristic equations and interpret eigenspaces for linear transformations.",
                "competency_identifier": None,
            }
        ],
    },
    {
        "subject_identifier": "programming-problem-solving",
        "identifier": "python-concurrency-foundations",
        "name": "Python Memory Model and Concurrency",
        "description": "Memory management, execution models, and concurrent programming patterns in Python.",
        "order_index": 0,
        "skill_names": ["Python", "Git"],
        "objectives": [
            {
                "identifier": "lo-prog-py-memory-gil",
                "title": "Analyze Python Memory and GIL Behavior",
                "description": "Explain reference counting, garbage collection, and GIL impact on threaded workloads.",
                "competency_identifier": "comp-py-memory-gil",
            },
            {
                "identifier": "lo-prog-py-concurrency-debug",
                "title": "Diagnose AsyncIO and Threading Bugs",
                "description": "Identify race conditions, deadlocks, and event-loop blocking in Python programs.",
                "competency_identifier": "comp-py-concurrency-debugging",
            },
        ],
    },
    {
        "subject_identifier": "digital-logic",
        "identifier": "boolean-algebra-fsm",
        "name": "Boolean Algebra and Finite State Machines",
        "description": "Logic minimization, Karnaugh maps, flip-flops, and synchronous state machine synthesis.",
        "order_index": 0,
        "skill_names": [],
        "objectives": [
            {
                "identifier": "lo-dl-fsm-design",
                "title": "Design Synchronous Finite State Machines",
                "description": "Translate state diagrams into Mealy and Moore sequential logic circuits.",
                "competency_identifier": None,
            }
        ],
    },
    {
        "subject_identifier": "data-structures-algorithms",
        "identifier": "trees-and-heaps",
        "name": "Trees, Heaps, and Balanced Search Structures",
        "description": "Binary trees, BST invariants, priority queues, and balanced tree traversals.",
        "order_index": 0,
        "skill_names": ["Python", "C++", "Java"],
        "objectives": [
            {
                "identifier": "lo-dsa-tree-traversals",
                "title": "Implement Tree and Heap Operations",
                "description": "Analyze time and space complexity of tree traversals and heapify operations.",
                "competency_identifier": None,
            }
        ],
    },
    {
        "subject_identifier": "data-structures-algorithms",
        "identifier": "graphs-and-shortest-paths",
        "name": "Graph Traversals and Shortest Paths",
        "description": "BFS, DFS, topological sort, Dijkstra, and minimum spanning trees.",
        "order_index": 1,
        "skill_names": ["Python", "C++", "SQL"],
        "objectives": [
            {
                "identifier": "lo-dsa-graph-algorithms",
                "title": "Apply Graph Search and Shortest Path Algorithms",
                "description": "Select and implement BFS, DFS, or Dijkstra based on edge weights and graph structure.",
                "competency_identifier": None,
            }
        ],
    },
    {
        "subject_identifier": "signals-and-systems",
        "identifier": "laplace-z-transforms",
        "name": "Laplace and Z-Transforms",
        "description": "S-plane and Z-plane representations, region of convergence, and system poles/zeros.",
        "order_index": 0,
        "skill_names": ["Python"],
        "objectives": [
            {
                "identifier": "lo-sig-pole-zero-analysis",
                "title": "Evaluate LTI System Stability via Poles and Zeros",
                "description": "Determine causality and BIBO stability from transfer function pole locations.",
                "competency_identifier": None,
            }
        ],
    },
    {
        "subject_identifier": "control-systems",
        "identifier": "bode-stability-analysis",
        "name": "Frequency Response and Bode Stability",
        "description": "Gain margin, phase margin, Bode plots, and closed-loop stability criteria.",
        "order_index": 0,
        "skill_names": ["Python"],
        "objectives": [
            {
                "identifier": "lo-ctrl-bode-margins",
                "title": "Determine Gain and Phase Margins from Bode Plots",
                "description": "Assess closed-loop stability and compensator design requirements from frequency response.",
                "competency_identifier": None,
            }
        ],
    },
    {
        "subject_identifier": "thermodynamics",
        "identifier": "first-second-laws-cycles",
        "name": "First and Second Laws & Power Cycles",
        "description": "Energy conservation, entropy generation, Carnot, Rankine, and Brayton cycles.",
        "order_index": 0,
        "skill_names": [],
        "objectives": [
            {
                "identifier": "lo-thermo-cycle-efficiency",
                "title": "Analyze Thermal Efficiency of Ideal Power Cycles",
                "description": "Compute work, heat transfer, and thermal efficiency across cyclic processes.",
                "competency_identifier": None,
            }
        ],
    },
    {
        "subject_identifier": "structural-analysis",
        "identifier": "beams-shear-bending",
        "name": "Shear Force and Bending Moment Diagrams",
        "description": "Static equilibrium, support reactions, shear force, and bending moment distributions in beams.",
        "order_index": 0,
        "skill_names": [],
        "objectives": [
            {
                "identifier": "lo-civil-sfd-bmd",
                "title": "Construct Shear Force and Bending Moment Diagrams",
                "description": "Derive internal shear and moment functions for statically determinate beams under distributed and point loads.",
                "competency_identifier": None,
            }
        ],
    },
]

SEED_PREREQUISITES: list[SeedPrerequisiteEntry] = [
    {
        "topic_subject": "data-structures-algorithms",
        "topic_identifier": "graphs-and-shortest-paths",
        "prereq_subject": "data-structures-algorithms",
        "prereq_identifier": "trees-and-heaps",
        "relationship_type": PrerequisiteType.REQUIRED,
    },
    {
        "topic_subject": "signals-and-systems",
        "topic_identifier": "laplace-z-transforms",
        "prereq_subject": "engineering-mathematics",
        "prereq_identifier": "linear-algebra-eigenvalues",
        "relationship_type": PrerequisiteType.RECOMMENDED,
    },
    {
        "topic_subject": "control-systems",
        "topic_identifier": "bode-stability-analysis",
        "prereq_subject": "signals-and-systems",
        "prereq_identifier": "laplace-z-transforms",
        "relationship_type": PrerequisiteType.REQUIRED,
    },
]


def seed_taxonomy(db: Session) -> TaxonomySeedReport:
    """
    Idempotently seed the Phase 6.2 multi-discipline taxonomy.
    Resolves existing Skills and Competencies by canonical name/identifier without
    inventing new catalog entries.
    """
    report = TaxonomySeedReport()

    # 1. Disciplines
    discipline_by_ident: dict[str, EngineeringDiscipline] = {}
    for entry in SEED_DISCIPLINES:
        existing_disc = db.execute(
            select(EngineeringDiscipline).where(
                func.lower(EngineeringDiscipline.identifier) == entry["identifier"]
            )
        ).scalar_one_or_none()
        if existing_disc is None:
            existing_disc = EngineeringDiscipline(
                identifier=entry["identifier"],
                name=entry["name"],
                description=entry["description"],
                is_active=True,
            )
            db.add(existing_disc)
            db.flush()
            report.disciplines_created += 1
        discipline_by_ident[entry["identifier"]] = existing_disc

    # 2. Subjects & DisciplineSubject links
    subject_by_ident: dict[str, Subject] = {}
    for subj_entry in SEED_SUBJECTS:
        existing_subj = db.execute(
            select(Subject).where(
                func.lower(Subject.identifier) == subj_entry["identifier"]
            )
        ).scalar_one_or_none()
        if existing_subj is None:
            existing_subj = Subject(
                identifier=subj_entry["identifier"],
                name=subj_entry["name"],
                description=subj_entry["description"],
                is_active=True,
            )
            db.add(existing_subj)
            db.flush()
            report.subjects_created += 1
        subject_by_ident[subj_entry["identifier"]] = existing_subj

        for link_entry in subj_entry["disciplines"]:
            disc = discipline_by_ident[link_entry["discipline_identifier"]]
            existing_link = db.execute(
                select(DisciplineSubject).where(
                    DisciplineSubject.discipline_id == disc.id,
                    DisciplineSubject.subject_id == existing_subj.id,
                )
            ).scalar_one_or_none()
            if existing_link is None:
                db.add(
                    DisciplineSubject(
                        discipline_id=disc.id,
                        subject_id=existing_subj.id,
                        order_index=link_entry["order_index"],
                        is_core=link_entry["is_core"],
                    )
                )
                db.flush()
                report.discipline_subject_links_created += 1

    # 3. Pre-load existing Skill & Competency lookup maps (read-only)
    skill_map: dict[str, Skill] = {
        s.canonical_name.strip().lower(): s
        for s in db.execute(select(Skill)).scalars().all()
    }
    competency_map: dict[str, Competency] = {
        c.identifier.strip().lower(): c
        for c in db.execute(select(Competency)).scalars().all()
    }

    # 4. Topics, TopicSkills, and LearningObjectives
    topic_by_key: dict[tuple[str, str], Topic] = {}
    for t_entry in SEED_TOPICS:
        subj = subject_by_ident[t_entry["subject_identifier"]]
        existing_topic = db.execute(
            select(Topic).where(
                Topic.subject_id == subj.id,
                func.lower(Topic.identifier) == t_entry["identifier"],
            )
        ).scalar_one_or_none()
        if existing_topic is None:
            existing_topic = Topic(
                subject_id=subj.id,
                identifier=t_entry["identifier"],
                name=t_entry["name"],
                description=t_entry["description"],
                order_index=t_entry["order_index"],
                is_active=True,
            )
            db.add(existing_topic)
            db.flush()
            report.topics_created += 1
        topic_by_key[(t_entry["subject_identifier"], t_entry["identifier"])] = (
            existing_topic
        )

        # Map existing Skills
        for skill_name in t_entry["skill_names"]:
            skill = skill_map.get(skill_name.strip().lower())
            if skill is None:
                if skill_name not in report.missing_skills:
                    report.missing_skills.append(skill_name)
                continue
            existing_ts = db.execute(
                select(TopicSkill).where(
                    TopicSkill.topic_id == existing_topic.id,
                    TopicSkill.skill_id == skill.id,
                )
            ).scalar_one_or_none()
            if existing_ts is None:
                db.add(TopicSkill(topic_id=existing_topic.id, skill_id=skill.id))
                db.flush()
                report.topic_skills_created += 1

        # LearningObjectives with optional Competency link
        for obj_entry in t_entry["objectives"]:
            existing_lo = db.execute(
                select(LearningObjective).where(
                    func.lower(LearningObjective.identifier) == obj_entry["identifier"]
                )
            ).scalar_one_or_none()
            if existing_lo is None:
                comp_id = None
                comp_ident = obj_entry["competency_identifier"]
                if comp_ident is not None:
                    comp = competency_map.get(comp_ident.strip().lower())
                    if comp is None:
                        if comp_ident not in report.missing_competencies:
                            report.missing_competencies.append(comp_ident)
                    else:
                        comp_id = comp.id

                db.add(
                    LearningObjective(
                        topic_id=existing_topic.id,
                        competency_id=comp_id,
                        identifier=obj_entry["identifier"],
                        title=obj_entry["title"],
                        description=obj_entry["description"],
                        is_active=True,
                    )
                )
                db.flush()
                report.objectives_created += 1

    # 5. Prerequisites (validated through TaxonomyService for DAG acyclicity)
    taxonomy_service = TaxonomyService(db)
    for prereq_entry in SEED_PREREQUISITES:
        topic = topic_by_key[
            (prereq_entry["topic_subject"], prereq_entry["topic_identifier"])
        ]
        prereq_topic = topic_by_key[
            (prereq_entry["prereq_subject"], prereq_entry["prereq_identifier"])
        ]
        existing_prereq = db.execute(
            select(TopicPrerequisite).where(
                TopicPrerequisite.topic_id == topic.id,
                TopicPrerequisite.prerequisite_topic_id == prereq_topic.id,
            )
        ).scalar_one_or_none()
        if existing_prereq is None:
            taxonomy_service.add_topic_prerequisite(
                topic.id,
                prereq_topic.id,
                prereq_entry["relationship_type"],
                commit=False,
            )
            report.prerequisites_created += 1

    db.commit()
    return report
