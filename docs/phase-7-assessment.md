# NextRound — Phase 7: Architecture & Product Gap Assessment

**Date:** 2027-01-01  
**Baseline:** `develop` @ `4e8e0fd` (`861 passed, 0 failed, 48 skipped` on SQLite; live PostgreSQL unavailable in local dev)  
**Scope:** Backend-first architecture, product completeness, API consistency, security, testing, and Phase 7 roadmap.

---

## 1. Executive Summary

Phases 1–6.8 have delivered a coherent, well-tested, deterministic backend spanning candidate intelligence, provenance-backed claims and GitHub evidence, target role gap analysis, versioned formal assessments with lease-fenced evaluation and manual review, multi-discipline taxonomy, hybrid learning content, practice analytics, preparation recommendations, study planning, and admin authoring for learning/practice/competencies/assessments.

The primary gaps entering Phase 7 are no longer missing core domain engines—they are **operational readiness, catalog administration completeness, evaluator/publication consistency, candidate journey friction, and PostgreSQL/production hardening**:

1. **Verified Defect — Publish/Evaluator Mismatch:** `AssessmentCatalogService.publish_assessment()` allows publishing `CODING`, `CODE_ANALYSIS`, and `FREE_RESPONSE` tasks with `EvaluationMode.AUTOMATED`, yet `StandardAssessmentEvaluator.evaluate()` raises `EvaluatorFatalError` for any `AUTOMATED` task other than `MULTIPLE_CHOICE`.
2. **Verified Security/Ops Gaps:** `Settings.JWT_SECRET` ships with a static default without a production startup guard; `auth.py` lacks refresh/revocation/password-change flows; `GET /` healthcheck does not probe DB or worker health; and `EvaluationWorker` only runs embedded in FastAPI's `lifespan` (unsafe for multi-worker Uvicorn deployments).
3. **Verified Admin/Catalog Gaps:** While Learning, Practice, Competencies, and Assessments now have admin APIs, **Skills** (`SkillService`), **Taxonomy** (disciplines, subjects, topics, prerequisites, learning objectives), **User/Role management** (promoting `reviewer`/`admin`), and **Verification/Evidence administration** have no HTTP admin endpoints and rely on DB seeders or direct DB edits.
4. **Inferred Product Friction:** Candidates face a fragmented multi-step onboarding flow (resume upload → parse → onboard → disciplines → targets → evidence sources → study plan) with no unified onboarding status endpoint, and practice item completions are not linked back to `StudyPlan` `PlannedActivity` progress.
5. **Testing & Maintenance Debt:** 48 PostgreSQL-gated tests (plus Stage 5.3A's `pg_advisory_xact_lock` version concurrency) have not been verified against a live PostgreSQL server; `assessment_attempt_service.py` has 3 Mypy `union-attr` errors; older services raise `HTTPException` directly; and `docs/project-vision.md` / `docs/development-roadmap.md` are severely out of date.

---

## 2. Repository Audit: Implemented Surface vs. Documentation

### 2.1 Implemented Backend Inventory (Verified)

| Subsystem | Models / Migrations | API Router (`backend/app/api/endpoints/`) | Status |
| --- | --- | --- | --- |
| Auth & Users | `User` (`001`) | `auth.py` (2), `users.py` (2) | Basic JWT register/login + `/users/me` |
| Resumes & Parsing | `Resume`, `ResumeParse` (`002`, `003`) | `resumes.py` (5) | Upload, parse, deterministic onboarding |
| Candidate Intelligence | `CandidateProfile`, `CandidateTarget`, `CandidateClaim`, `Skill`, `CandidateSkill`, `EvidenceSource`, `EvidenceItem`, `VerificationResult`, `RoleRequirement` (`004`–`010`, `014`, `015`) | `candidate_profiles.py` (7), `candidate_targets.py` (15), `candidate_claims.py` (4), `candidate_skills.py` (7), `evidence_sources.py` (6), `role_requirements.py` (0 — consolidated) | Full candidate read/write + GitHub collector + coverage & gap analysis |
| Formal Assessments & Evaluation | `Competency`, `AssessmentDefinition`, `AssessmentTask`, `EvaluationRubric`, `AssessmentAttempt`, `TaskSubmission`, `EvaluationRun`, `TaskEvaluation`, `CriterionEvaluation` (`011`–`013`) | `assessments.py` (2), `assessments_authoring.py` (12), `assessment_attempts.py` (10), `competencies.py` (4), `reviews.py` (7) | Versioned authoring, candidate attempts, lease-fenced worker, manual review, evidence projection |
| Recommendations | Uses assessment/gap/skill models | `preparation.py` (1) + `GET /candidate-targets/{id}/recommendations` | Deterministic placement & preparation recommendations |
| Taxonomy & Learning | `EngineeringDiscipline`, `Subject`, `Topic`, `TopicSkill`, `TopicPrerequisite`, `LearningObjective`, `StudyMaterial`, `ExternalResource` (`016`, `017`) | `taxonomy.py` (6), `candidate_disciplines.py` (2), `learning.py` (4), `learning_authoring.py` (10) | Candidate read + Learning authoring (no Taxonomy/Skill authoring API) |
| Practice Engine | `PracticeItem`, `PracticeSession`, `PracticeSessionItem` (`018`) | `practice.py` (7), `practice_analytics.py` (5), `practice_authoring.py` (7) | Authoring, sessions, deterministic MCQ/numerical/self-assessed evaluators, analytics |
| Study Planning | `StudyPlan`, `StudyPlanTopic`, `PlannedActivity` (`019`) | `study_plans.py` (20) | Full CRUD, preparation import, progress, prerequisite advisories |

### 2.2 Documentation Drift (Verified Defect)

* **Evidence:** [`docs/project-vision.md`](file:///D:/NextRound/docs/project-vision.md) and [`docs/development-roadmap.md`](file:///D:/NextRound/docs/development-roadmap.md) describe an outdated vision (a "5-Pillar Placement Readiness Score out of 100", spaCy NER, and local Ollama LLMs).
* **Impact:** Contradicts the implemented platform's core invariants (no aggregate readiness score, deterministic rule-based extraction/matching, anti-score-inflation).
* **Priority:** Technical debt / maintenance.

---

## 3. Concrete Findings & Gap Analysis

### 3.1 Verified Defects & Inconsistencies

1. **Publish Allows Unevaluatable `(TaskType, EvaluationMode)` Combinations**
   * **Problem:** [`AssessmentCatalogService.publish_assessment()`](file:///D:/NextRound/backend/app/services/assessment_catalog_service.py) checks that every task has a prompt, an `EvaluationRubric`, and an active `Competency`, but never validates that `task.task_type` is supported by `task.rubric.evaluation_mode`. Meanwhile, [`StandardAssessmentEvaluator.evaluate()`](file:///D:/NextRound/backend/app/workers/evaluators/standard.py#L130-L154) raises `EvaluatorFatalError` for `EvaluationMode.AUTOMATED` whenever `task_type != TaskType.MULTIPLE_CHOICE`.
   * **Evidence:** `standard.py:130-154` vs. `assessment_catalog_service.py` (`publish_assessment`).
   * **Impact:** Admins can publish `CODING` / `CODE_ANALYSIS` / `FREE_RESPONSE` assessments marked `AUTOMATED` whose candidate attempts will deterministically fail in the evaluation worker.
   * **Priority:** **MVP blocker**.

2. **Default `JWT_SECRET` Accepted Outside Development**
   * **Problem:** [`Settings`](file:///D:/NextRound/backend/app/config/settings.py#L51-L53) defines `JWT_SECRET = "dev_secret_key_change_in_production_123456789"` with no validator rejecting the default secret when `ENVIRONMENT != "development"`.
   * **Impact:** Misconfigured staging/production deployments silently sign tokens with a publicly committed secret.
   * **Priority:** **MVP blocker**.

3. **Embedded-Only `EvaluationWorker` Lifecycle**
   * **Problem:** [`main.py`](file:///D:/NextRound/backend/main.py#L20-L53) starts `EvaluationWorker` inside FastAPI's `lifespan` when `EVALUATION_WORKER_ENABLED=True`, with no standalone CLI/process entrypoint (`python -m app.workers`).
   * **Impact:** Running multiple API worker processes (`uvicorn --workers 4`) spawns redundant polling threads or requires disabling evaluation on all but one instance; there is also no readiness/liveness probe inspecting DB or worker heartbeat.
   * **Priority:** **High-priority improvement**.

4. **Pre-Existing Mypy Errors & Deprecated HTTP 422 Constants**
   * **Problem:** `mypy` reports 3 `union-attr` errors in [`assessment_attempt_service.py`](file:///D:/NextRound/backend/app/services/assessment_attempt_service.py) (lines 961, 962, 1258). Older services ([`candidate_service.py`](file:///D:/NextRound/backend/app/services/candidate_service.py), [`evidence_source_service.py`](file:///D:/NextRound/backend/app/services/evidence_source_service.py), [`parse_service.py`](file:///D:/NextRound/backend/app/services/parse_service.py)) still use `status.HTTP_422_UNPROCESSABLE_ENTITY` (emitting 48 deprecation warnings in pytest) and raise `HTTPException` directly in the service layer.
   * **Priority:** **Technical debt / maintenance**.

---

### 3.2 Missing Admin & Operational Workflows (Verified)

5. **No Admin API for Skills & Taxonomy Catalogs**
   * **Problem:** [`skill_service.py`](file:///D:/NextRound/backend/app/services/skill_service.py) and [`taxonomy_service.py`](file:///D:/NextRound/backend/app/services/taxonomy_service.py) (disciplines, subjects, topics, topic-skill mappings, topic prerequisites, learning objectives) have rich validation and DAG cycle checks, but [`taxonomy.py`](file:///D:/NextRound/backend/app/api/endpoints/taxonomy.py) only exposes 6 read-only routes and `skills` has no router at all.
   * **Impact:** Admins can author competencies, learning content, practice items, and assessments via API, but cannot register a new canonical `Skill` or `Topic` without running DB seed scripts.
   * **Priority:** **High-priority improvement**.

6. **No Admin User / Role Management API**
   * **Problem:** [`users.py`](file:///D:/NextRound/backend/app/api/endpoints/users.py) only exposes `/users/me` (`GET`, `PATCH`), and [`auth.py`](file:///D:/NextRound/backend/app/api/endpoints/auth.py) registers all users as `candidate`. No endpoint exists to assign `reviewer` or `admin` roles or deactivate accounts.
   * **Impact:** Reviewer and admin accounts cannot be provisioned via API.
   * **Priority:** **MVP blocker** (for operational multi-user deployment).

7. **No Auth Lifecycle Beyond Login/Register**
   * **Problem:** [`auth.py`](file:///D:/NextRound/backend/app/api/endpoints/auth.py) has only `/register` and `/login` with a 60-minute `ACCESS_TOKEN_EXPIRE_MINUTES`. There is no password-change endpoint, refresh-token flow, or login rate limiting.
   * **Priority:** **High-priority improvement**.

8. **No Health / Readiness Endpoint for DB & Worker**
   * **Problem:** `GET /` in [`main.py`](file:///D:/NextRound/backend/main.py#L79-L81) returns static `{"status": "ok"}` without checking database connectivity or `app.state.evaluation_worker.is_running`.
   * **Priority:** **High-priority improvement**.

---

### 3.3 Candidate Journey & Product Gaps (Inferred from API Surface)

9. **Fragmented Candidate Onboarding Experience**
   * **Problem:** A new candidate must orchestrate 6+ separate endpoints (`POST /resumes/upload`, `parse`, `onboard`, `candidate-disciplines`, `candidate-targets`, `evidence-sources` + `collect`, `study-plans/from-preparation`) with no single `GET /candidate-profile/onboarding-status` summary showing completed vs. pending setup steps.
   * **Impact:** High friction for frontend integration and incomplete-profile states (e.g., calling `GET /preparation` before selecting a discipline or target).
   * **Priority:** **High-priority improvement**.

10. **Disconnected Study Plan Activities vs. Practice / Learning Progress**
    * **Problem:** `StudyPlan` `PlannedActivity` records (`STUDY_MATERIAL`, `PRACTICE_ITEM`, `EXTERNAL_RESOURCE`) track manual candidate completion (`COMPLETED`, `SKIPPED`), while `PracticeSession` / `PracticeAnalytics` track actual practice completions independently. Completing a `PracticeItem` in `/practice` does not surface or sync into the candidate's `StudyPlan` view.
    * **Impact:** Candidates must manually re-mark items they already practiced, weakening the preparation-to-planning loop (while still keeping practice strictly separate from formal verified competency).
    * **Priority:** **Later enhancement**.

11. **Limited Automated Evaluation for `CODING` / `CODE_ANALYSIS` Tasks**
    * **Problem:** Formal assessments support `MULTIPLE_CHOICE` (`AUTOMATED`), `RUBRIC_MANUAL`, and `RUBRIC_SEMI_AUTOMATED` (which still only automates MCQ criteria). `CODING` and `CODE_ANALYSIS` tasks cannot be auto-evaluated without manual review.
    * **Impact:** Operational bottleneck on human reviewers for coding assessments. (Requires careful sandboxing if code execution is introduced, or deterministic AST/pattern checks as an intermediate step.)
    * **Priority:** **Later enhancement**.

12. **Dead / Empty Router File (`role_requirements.py`)**
    * **Problem:** [`backend/app/api/endpoints/role_requirements.py`](file:///D:/NextRound/backend/app/api/endpoints/role_requirements.py) is a 1-line comment stub (`# Deprecated: ...`) with 0 routes.
    * **Priority:** **Technical debt / maintenance**.

---

### 3.4 Testing & PostgreSQL Verification Gaps (Verified)

13. **Live PostgreSQL Verification Gap**
    * **Problem:** In the current environment (`localhost:5432` unreachable), **48 PostgreSQL-gated tests** are skipped on every run, and Stage 5.3A's `pg_advisory_xact_lock` version-allocation serialization in `create_definition()` / `create_revision()` has only been tested via a mocked dialect spy on SQLite.
    * **Priority:** **MVP blocker** (must be executed in CI or a live PostgreSQL environment before release).

14. **Shared-Session Isolation Pattern in Older Tests**
    * **Problem:** While Stage 5.3C fixed the `AUTOCOMMIT` leak in `test_assessment_attempts.py`, other tests using raw engine connections on SQLite `StaticPool` must be guarded against committing into `conftest.py`'s shared in-memory DB.
    * **Priority:** **Technical debt / maintenance**.

---

## 4. Prioritized Findings Summary

| Priority Bucket | Items |
| --- | --- |
| **MVP Blockers** | 1. Validate `(task_type, evaluation_mode)` compatibility on `publish_assessment()` & `set_task_rubric()`.<br>2. Reject default `JWT_SECRET` when `ENVIRONMENT != "development"`.<br>3. Admin user/role management API (provision `reviewer`/`admin`, activate/deactivate).<br>4. Live PostgreSQL CI/verification pass covering all 48 skipped concurrency tests + Stage 5.3A version locking. |
| **High-Priority Improvements** | 1. Admin Skills & Taxonomy Authoring API (reusing `SkillService` & `TaxonomyService`).<br>2. Standalone `EvaluationWorker` CLI entrypoint + `/health/ready` DB & worker readiness probe.<br>3. Auth hardening: password change, refresh tokens, basic login rate limiting.<br>4. Unified `GET /candidate-profile/onboarding-status` summary endpoint. |
| **Later Enhancements** | 1. Practice-to-StudyPlan progress synchronization (read-only enrichment or opt-in completion sync, preserving formal vs. practice separation).<br>2. Deterministic static/AST or sandboxed `CODING` / `CODE_ANALYSIS` evaluator.<br>3. Candidate-initiated verification refresh / re-matching workflows. |
| **Technical Debt / Maintenance** | 1. Fix 3 Mypy `union-attr` errors in `assessment_attempt_service.py`.<br>2. Replace `HTTP_422_UNPROCESSABLE_ENTITY` with `HTTP_422_UNPROCESSABLE_CONTENT` and migrate older services from `HTTPException` to domain exceptions.<br>3. Remove dead `role_requirements.py` stub.<br>4. Rewrite `docs/project-vision.md` and `docs/development-roadmap.md` to match actual Phases 1–6.8 architecture. |

---

## 5. Proposed Phase 7 Implementation Roadmap

All stages remain **backend-first**, introduce **no external AI dependencies**, and **no aggregate readiness score**.

### Stage 7.1 — Production Hardening, Evaluator Safety & PostgreSQL Verification *(Recommended First Stage)*
* **Scope:**
  * Enforce `(task_type, evaluation_mode)` compatibility in `AssessmentCatalogService.set_task_rubric()` and `publish_assessment()` (rejecting `AUTOMATED` for non-MCQ tasks until an automated runner exists).
  * Add production `JWT_SECRET` guard in `Settings` when `ENVIRONMENT != "development"`.
  * Add `GET /health/ready` checking DB `SELECT 1` and worker status, plus a standalone `python -m app.workers` CLI runner.
  * Run the full suite (including all 48 PostgreSQL concurrency tests + new live PostgreSQL concurrency tests for `create_definition` / `create_revision`) against a live PostgreSQL container.
* **Acceptance Criteria:** Zero `EvaluatorFatalError`s possible from valid published definitions; non-dev startup fails fast on default `JWT_SECRET`; live PostgreSQL suite passes 100%.

### Stage 7.2 — Admin Catalog & Role Management Completion
* **Scope:**
  * Expose admin-only (`require_admin`) endpoints for `SkillService` (`/api/v1/skills`) and `TaxonomyService` (`/api/v1/taxonomy/authoring`: disciplines, subjects, topics, topic-skills, prerequisites, learning objectives).
  * Expose admin user/role management (`GET /api/v1/users`, `PATCH /api/v1/users/{id}/role`, `PATCH /api/v1/users/{id}/status`) with self-demotion/self-lockout safeguards.
* **Dependencies:** Stage 7.1.
* **Acceptance Criteria:** Full end-to-end catalog authoring (Skill → Taxonomy → Competency → Learning/Practice → Assessment) works purely via admin HTTP APIs without DB seeders.

### Stage 7.3 — Auth Lifecycle & Candidate Onboarding Consolidation
* **Scope:**
  * Add password-change (`POST /api/v1/auth/change-password`), refresh-token flow, and login rate-limiting/lockout protection.
  * Add `GET /api/v1/candidate-profile/onboarding-status` aggregating profile, resume parse, disciplines, targets, evidence sources, and active study plan status into a single read-only checklist (no aggregate score).
* **Dependencies:** Stage 7.1.
* **Acceptance Criteria:** Candidates can manage credentials securely and inspect complete onboarding readiness in one API call.

### Stage 7.4 — Technical Debt Cleanup & Documentation Alignment
* **Scope:**
  * Fix 3 Mypy errors in `assessment_attempt_service.py`, replace deprecated `HTTP_422_UNPROCESSABLE_ENTITY`, remove `role_requirements.py` stub, and update `docs/project-vision.md` / `docs/development-roadmap.md` to reflect the implemented architecture.
* **Acceptance Criteria:** `mypy app/` clean on assessment services, zero Starlette 422 deprecation warnings, accurate docs.

### Stage 7.5 — Practice-to-StudyPlan Sync & Extended Evaluators *(Optional / Post-MVP)*
* **Scope:**
  * Enrich `StudyPlanView` activities with linked practice/learning completion signals (without altering formal competency verification).
  * Evaluate deterministic AST/lint or sandboxed execution for `CODING` / `CODE_ANALYSIS` tasks.

---

### Recommended Immediate Next Step

Begin with **Stage 7.1 (Production Hardening, Evaluator Safety & PostgreSQL Verification)**, starting with the `(task_type, evaluation_mode)` publication guard and production `JWT_SECRET` validation, followed by live PostgreSQL verification.
