from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from loguru import logger
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.api import api_router
from app.config.settings import settings
from app.core.logging import setup_logging
from app.db.session import SessionLocal, get_db
from app.middleware.logging_middleware import LoggingMiddleware
from app.workers import EvaluationWorker

_DEV_TEST_ENVIRONMENTS = frozenset({"development", "dev", "local", "test", "testing"})

# Initialize logging system using loguru interceptors
setup_logging()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """FastAPI application lifespan context manager managing background worker lifecycle."""
    worker: EvaluationWorker | None = None
    if settings.EVALUATION_WORKER_ENABLED:
        existing_worker = getattr(app.state, "evaluation_worker", None)
        if existing_worker is not None and existing_worker.is_running:
            logger.warning(
                "Evaluation worker already running in this application process; skipping duplicate startup."
            )
        else:
            if settings.ENVIRONMENT.strip().lower() not in _DEV_TEST_ENVIRONMENTS:
                logger.warning(
                    "Embedded EvaluationWorker is enabled in non-development environment; "
                    "prefer running the standalone worker process ('python -m app.workers')."
                )
            logger.info("Starting background evaluation worker via FastAPI lifespan...")
            session_factory = getattr(app.state, "db_session_factory", SessionLocal)
            worker = EvaluationWorker(
                session_factory=session_factory,
                enabled=True,
            )
            worker.start()
            app.state.evaluation_worker = worker

    yield

    if worker is not None:
        logger.info("Stopping background evaluation worker via FastAPI lifespan...")
        stopped = worker.stop(
            timeout=settings.EVALUATION_WORKER_SHUTDOWN_TIMEOUT_SECONDS
        )
        if not stopped:
            logger.error(
                f"Evaluation worker '{worker.worker_id}' failed to terminate within "
                f"{settings.EVALUATION_WORKER_SHUTDOWN_TIMEOUT_SECONDS}s bounded shutdown timeout."
            )
        else:
            logger.info(f"Evaluation worker '{worker.worker_id}' stopped gracefully.")
        app.state.evaluation_worker = None


app = FastAPI(
    title=settings.PROJECT_NAME,
    openapi_url=f"{settings.API_V1_STR}/openapi.json",
    docs_url=f"{settings.API_V1_STR}/docs",
    redoc_url=f"{settings.API_V1_STR}/redoc",
    lifespan=lifespan,
)

# Configure request tracking logging middleware
app.add_middleware(LoggingMiddleware)

# Configure Cross-Origin Resource Sharing (CORS)
if settings.BACKEND_CORS_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[str(origin) for origin in settings.BACKEND_CORS_ORIGINS],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

# Include application route aggregates
app.include_router(api_router, prefix=settings.API_V1_STR)


@app.get("/", tags=["healthcheck"])
def healthcheck() -> dict[str, str]:
    """Basic healthcheck endpoint to verify FastAPI online status."""
    return {"status": "ok", "project": settings.PROJECT_NAME}


@app.get("/health/live", tags=["healthcheck"])
def liveness() -> dict[str, str]:
    """Process liveness probe."""
    return {"status": "ok"}


@app.get("/health/ready", tags=["healthcheck"])
def readiness(db: Session = Depends(get_db)) -> JSONResponse:
    """Readiness probe verifying database connectivity and embedded worker state (if enabled)."""
    worker_enabled = settings.EVALUATION_WORKER_ENABLED
    embedded_worker = getattr(app.state, "evaluation_worker", None)
    if not worker_enabled:
        worker_state = "external_or_disabled"
    elif embedded_worker is not None and embedded_worker.is_running:
        worker_state = "running"
    else:
        worker_state = "stopped"

    try:
        db.execute(text("SELECT 1"))
    except Exception:
        logger.exception("Readiness check failed during database probe.")
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "unready",
                "database": "unavailable",
                "worker": worker_state,
            },
        )

    if worker_enabled and worker_state != "running":
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "unready",
                "database": "ok",
                "worker": worker_state,
            },
        )

    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={
            "status": "ok",
            "database": "ok",
            "worker": worker_state,
        },
    )


if __name__ == "__main__":
    import uvicorn

    logger.info("Booting Uvicorn backend dev-server...")
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
