# NextRound Phase 7.1 — Implementation Plan: Production Hardening, Evaluator Safety & PostgreSQL Verification

**Date:** 2027-01-01  
**Baseline:** `develop` @ `4e8e0fd`  
**Status:** Planning Complete (No application code or migrations modified)

---

## 1. Workstream 7.1A — Evaluator Compatibility

### 1.1 Verified `(TaskType, EvaluationMode)` Compatibility Matrix

Traced directly from [`StandardAssessmentEvaluator.evaluate()`](file:///D:/NextRound/backend/app/workers/evaluators/standard.py#L100-L165), [`evaluate_semi_automated_task()`](file:///D:/NextRound/backend/app/workers/evaluators/manual.py#L90-L172), [`build_manual_task_evaluation()`](file:///D:/NextRound/backend/app/workers/evaluators/manual.py#L45-L88), and [`evaluate_mcq_task()`](file:///D:/NextRound/backend/app/workers/evaluators/mcq.py):

| `TaskType` | `AUTOMATED` | `RUBRIC_MANUAL` | `RUBRIC_SEMI_AUTOMATED` |
| --- | --- | --- | --- |
| `MULTIPLE_CHOICE` | **Supported** (`evaluate_mcq_task`) | **Supported** (`build_manual_task_evaluation`) | **Supported** (`evaluate_semi_automated_task`: automated criteria via MCQ, rest manual; if automated IDs present, all must exist in `criteria`) |
| `CODING` | **Unsupported** (`EvaluatorFatalError`) | **Supported** | **Supported only with 0 automated criteria** (`EvaluatorFatalError` if `extract_automated_criterion_ids(...)` is non-empty) |
| `CODE_ANALYSIS` | **Unsupported** (`EvaluatorFatalError`) | **Supported** | **Supported only with 0 automated criteria** (`EvaluatorFatalError` if `extract_automated_criterion_ids(...)` is non-empty) |
| `FREE_RESPONSE` | **Unsupported** (`EvaluatorFatalError`) | **Supported** | **Supported only with 0 automated criteria** (`EvaluatorFatalError` if `extract_automated_criterion_ids(...)` is non-empty) |

### 1.2 Implementation Approach

* Add a single shared validation helper (e.g., `validate_task_rubric_compatibility(task_type, evaluation_mode, criteria, rubric_metadata)` in `app/services/assessment_catalog_service.py` or a dedicated small module `app/services/assessment_rubric_compatibility.py` reused by `AssessmentCatalogService`), raising `AssessmentValidationError` (`422` in authoring API) when:
  1. `evaluation_mode == EvaluationMode.AUTOMATED` and `task_type != TaskType.MULTIPLE_CHOICE`.
  2. `evaluation_mode == EvaluationMode.RUBRIC_SEMI_AUTOMATED` and `task_type != TaskType.MULTIPLE_CHOICE` and `extract_automated_criterion_ids(criteria, rubric_metadata)` is non-empty.
  3. `evaluation_mode == EvaluationMode.RUBRIC_SEMI_AUTOMATED` and `task_type == TaskType.MULTIPLE_CHOICE` and `automated_ids` is non-empty but contains IDs not present in `criteria`.
* Invoke this validator at **every** authoring and publication boundary:
  * `_add_task_internal()` (when `task_in.rubric` is provided during `create_definition()` or `add_task_to_draft()`).
  * `update_draft_task()` (when `task_type` changes on a task that already has `task.rubric`).
  * `set_task_rubric()` (when assigning/replacing a task's rubric).
  * `publish_assessment()` (re-validating all tasks + rubrics before `DRAFT -> PUBLISHED` to block pre-existing/seeded inconsistent definitions).

### 1.3 Likely Files Changed

* `backend/app/services/assessment_catalog_service.py`
* `backend/tests/test_assessment_authoring_service.py`
* `backend/tests/test_assessment_authoring_api.py`

### 1.4 Dependencies, Risks & Acceptance Criteria

* **Dependencies:** Reuses `extract_automated_criterion_ids()` from `app/workers/evaluators/manual.py` (no duplicated criterion-ID parsing).
* **Risk:** Existing tests in `test_assessments.py`, `test_assessment_authoring_service.py`, or `test_assessment_authoring_api.py` that seed `CODING` tasks with `EvaluationMode.AUTOMATED` and call `publish_assessment()` will now be rejected with `AssessmentValidationError` (`422`) and must be updated to `RUBRIC_MANUAL` (or `MULTIPLE_CHOICE` for `AUTOMATED`).
* **Acceptance Criteria:** All invalid `(TaskType, EvaluationMode)` combinations are rejected with `AssessmentValidationError` (`422`) on `create_definition`, `add_task_to_draft`, `update_draft_task`, `set_task_rubric`, and `publish_assessment`.

---

## 2. Workstream 7.1B — JWT Security

### 2.1 Current State & Policy

* [`Settings`](file:///D:/NextRound/backend/app/config/settings.py#L51-L53) defaults `JWT_SECRET` to `"dev_secret_key_change_in_production_123456789"`.
* [`docker-compose.yml`](file:///D:/NextRound/docker-compose.yml#L29) defaults `JWT_SECRET` to `"change_me_in_production_jwt_secret_key_123456789"`.
* [`backend/.env.example`](file:///D:/NextRound/backend/.env.example#L20) provides an example hex string.
* [`docker-compose.prod.yml`](file:///D:/NextRound/docker-compose.prod.yml#L27-L30) sets `ENVIRONMENT=production` and `JWT_SECRET=${JWT_SECRET}`.

### 2.2 Implementation Approach

* Add `@model_validator(mode="after")` `validate_jwt_security()` on [`Settings`](file:///D:/NextRound/backend/app/config/settings.py):
  * Normalize `env = self.ENVIRONMENT.strip().lower()`.
  * Define `DEV_TEST_ENVIRONMENTS = {"development", "dev", "local", "test", "testing"}`.
  * When `env not in DEV_TEST_ENVIRONMENTS` (covers `"production"`, `"prod"`, `"staging"`, empty, or unknown environments):
    1. Reject empty or whitespace-only `JWT_SECRET`.
    2. Reject known committed placeholder strings (the `Settings` default, the `docker-compose.yml` default, and `backend/.env.example` placeholder) without logging or echoing the secret value in the exception message.
    3. Require minimum length `>= 32` characters on `JWT_SECRET.strip()`.
  * Always reject empty `JWT_SECRET` even in dev/test; keep the existing default functional in `DEV_TEST_ENVIRONMENTS` for backward compatibility with local dev and pytest.

### 2.3 Likely Files Changed

* `backend/app/config/settings.py`
* `backend/tests/test_validation.py` (or a dedicated `backend/tests/test_settings_security.py`)

### 2.4 Acceptance Criteria

* Instantiating `Settings(ENVIRONMENT="production")` with default, empty, short (`< 32` chars), or known placeholder `JWT_SECRET` raises `ValidationError` without printing the secret.
* `Settings(ENVIRONMENT="development")` and `Settings(ENVIRONMENT="testing")` remain backward-compatible.

---

## 3. Workstream 7.1C — Worker Operations & Health Readiness

### 3.1 Current State

* [`EvaluationWorker`](file:///D:/NextRound/backend/app/workers/worker.py) exists and is started only inside [`main.py`](file:///D:/NextRound/backend/main.py#L20-L53) `lifespan` when `EVALUATION_WORKER_ENABLED=True`.
* No `backend/app/workers/__main__.py` exists; `GET /` in `main.py` returns static `{"status": "ok"}`.

### 3.2 Implementation Approach

* **Standalone Worker Entrypoint (`backend/app/workers/__main__.py`)**:
  * Support `python -m app.workers`.
  * Validate `settings` at startup, instantiate `EvaluationWorker(session_factory=SessionLocal, enabled=True)`, start the worker, and block on a `threading.Event` until `SIGINT` / `SIGTERM` (or `KeyboardInterrupt`).
  * Call `worker.stop(timeout=settings.EVALUATION_WORKER_SHUTDOWN_TIMEOUT_SECONDS)` on shutdown; exit non-zero (`sys.exit(1)`) if shutdown times out.
* **Duplicate Embedded Worker Prevention**:
  * Keep `EVALUATION_WORKER_ENABLED=False` by default so API containers do not run an embedded worker unless explicitly opted in.
  * Preserve `app.state.evaluation_worker` guard in `main.py` `lifespan` and log an explicit warning if `EVALUATION_WORKER_ENABLED=True` in `ENVIRONMENT=production` (recommending standalone `python -m app.workers`).
* **Health & Readiness Endpoints (`main.py`)**:
  * Keep `GET /` unchanged for backward compatibility.
  * Add `GET /health/live` → `200 {"status": "ok"}`.
  * Add `GET /health/ready`:
    * Execute `SELECT 1` against the active DB session (`app.state.db_session_factory` or `SessionLocal` / `get_db`); return `503 Service Unavailable` if DB is unreachable.
    * Inspect embedded worker state:
      * If `EVALUATION_WORKER_ENABLED=False`: report `"worker": "external_or_disabled"` and return **`200 OK`** (API readiness does not require an embedded worker).
      * If `EVALUATION_WORKER_ENABLED=True` and `app.state.evaluation_worker` is running: report `"worker": "running"` and return `200 OK`.
      * If `EVALUATION_WORKER_ENABLED=True` and worker is missing/stopped: report `"worker": "stopped"` and return `503 Service Unavailable`.

### 3.3 Likely Files Changed

* `backend/app/workers/__main__.py` (new)
* `backend/main.py`
* `backend/tests/test_main.py`
* `backend/tests/test_evaluation_worker.py` (or `test_worker_cli.py`)

### 3.4 Acceptance Criteria

* `python -m app.workers` starts, polls, and gracefully shuts down on signal.
* `GET /health/ready` returns `200` with DB up and worker disabled, `503` when DB fails, and `503` when `EVALUATION_WORKER_ENABLED=True` with a stopped worker.

---

## 4. Workstream 7.1D — PostgreSQL Verification & CI

### 4.1 Current State

* [`backend/tests/postgres_harness.py`](file:///D:/NextRound/backend/tests/postgres_harness.py) provides `PostgresSchemaHarness(use_alembic=True)` and [`conftest.py`](file:///D:/NextRound/backend/tests/conftest.py#L70-L98) provides `postgres_url` / `postgres_session_factory`.
* [`.github/workflows/backend-ci.yml`](file:///D:/NextRound/.github/workflows/backend-ci.yml) currently has **no PostgreSQL service container** (causing all 48 PostgreSQL-gated tests to skip in CI) and invokes `black --check` instead of `ruff format --check`.

### 4.2 Implementation Approach

* **Reproducible PostgreSQL Test Harness & Concurrency Tests (`backend/tests/test_assessment_postgres_concurrency.py`)**:
  * Using `postgres_session_factory` + `ThreadPoolExecutor` + `threading.Barrier`:
    1. Concurrent `create_definition()` calls for the same normalized identifier (`N` threads) → assert `N` distinct sequential versions `1..N`, zero `IntegrityError`s.
    2. Concurrent `create_revision()` calls from a published v1 (`N` threads) → assert `N` distinct sequential versions `2..N+1`, zero `IntegrityError`s.
    3. Mixed concurrent `create_definition()` + `create_revision()` calls → assert contiguous unique versions without collisions.
    4. Clean Alembic migration check (`PostgresSchemaHarness(url).setup(use_alembic=True)`) + authoring/attempt/evaluation smoke flow against PostgreSQL.
* **CI & Compose Alignment**:
  * Add a `postgres:17-alpine` service container to `.github/workflows/backend-ci.yml` with `TEST_POSTGRES_URL` so CI executes all 48+ PostgreSQL-gated tests and the new assessment version-concurrency tests on every PR/push.
  * Align `backend-ci.yml` formatting check with `ruff format --check app tests`.

### 4.3 Likely Files Changed

* `backend/tests/test_assessment_postgres_concurrency.py` (new)
* `.github/workflows/backend-ci.yml`

### 4.4 Acceptance Criteria

* Against `docker-compose.yml` PostgreSQL (`postgres:17-alpine`), Alembic migrations `001`–`019` apply cleanly, all 48 previously skipped PostgreSQL tests pass, and all new concurrent `create_definition()` / `create_revision()` tests pass without race failures.

---

## 5. Recommended Implementation Batches

1. **Batch 1 (7.1A + 7.1B):** Evaluator `(TaskType, EvaluationMode)` compatibility guard + `Settings` production `JWT_SECRET` validation + unit/API tests (updating any existing test fixtures that paired `CODING` with `AUTOMATED`).
2. **Batch 2 (7.1C):** Standalone `python -m app.workers` entrypoint + `/health/live` & `/health/ready` endpoints + tests.
3. **Batch 3 (7.1D):** `test_assessment_postgres_concurrency.py` + `.github/workflows/backend-ci.yml` PostgreSQL service & Ruff format alignment + full live PostgreSQL verification run.
