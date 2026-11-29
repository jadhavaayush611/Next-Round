from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from loguru import logger

from app.api.api import api_router
from app.config.settings import settings
from app.core.logging import setup_logging
from app.db.session import SessionLocal
from app.middleware.logging_middleware import LoggingMiddleware
from app.workers import EvaluationWorker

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


if __name__ == "__main__":
    import uvicorn

    logger.info("Booting Uvicorn backend dev-server...")
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
